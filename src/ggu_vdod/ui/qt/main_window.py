"""PySide6 main window providing 100% complete desktop downloader capabilities."""

from copy import deepcopy
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import urllib.parse

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog,
    QFrame, QGridLayout, QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
    QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSizePolicy, QSpinBox, QStackedWidget,
    QSystemTrayIcon, QTableWidget, QTableWidgetItem, QToolButton,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...config.manager import (
    normalize_sponsorblock_categories,
    normalize_sponsorblock_mode,
    settings_manager,
)
from ...config.paths import (
    get_active_config_dir_override,
    get_active_dep_manager,
    get_config_dir,
    get_default_ffmpeg_path,
    get_default_output_dir,
    set_active_dep_manager,
)
from ...config.store import (
    compute_settings_fingerprint, get_config_file, load_history,
    save_history, update_history_entry,
)
from ...core.archive_db import ArchiveDB
from ...core.command_search import CommandItem
from ...core.deps import DependencyManager
from ...core.plugins import (
    CommandEntry,
    PluginCatalog,
    PluginHost,
    PluginManifest,
    PluginStateStore,
    resolve_default_bundled_plugins_dir,
)
from ...core.constants import (
    APP_NAME, AUDIO_OUTPUT_FORMATS, AUDIO_QUALITIES,
    CHANNEL_OPTIONS, COMPRESSION_OPTIONS,
    DEFAULT_KEY_BINDINGS, DEFAULT_SPONSORBLOCK_CATEGORIES, FRAME_RATE_OPTIONS,
    SAMPLE_RATE_OPTIONS, SCROLL_SPEED_DEFAULT, SPONSORBLOCK_CATEGORIES,
    VIDEO_CODEC_OPTIONS,
    VIDEO_OUTPUT_FORMATS, VIDEO_QUALITIES, VIDEO_RESOLUTION_OPTIONS,
    ZOOM_DEFAULT_PERCENT,
    ZOOM_STEP_PERCENT, clamp_scroll_speed, clamp_zoom_percent,
)
from ...core.ingest import extract_urls_from_file, extract_urls_from_text
from ...core.pacing import normalize_batch_pacing
from ...core.playlist_filter import normalize_shorts_filter
from ...core.power_actions import (
    execute_power_action,
    is_power_transition_action,
    normalize_post_queue_action,
    should_trigger_post_queue_action,
)
from ...core.presets import (
    CREATOR_PRESETS,
    SMART_PRESETS,
    apply_preset_to_settings,
    build_preset_from_settings,
    delete_custom_preset,
    get_preset_by_id,
    is_builtin_preset_id,
    list_all_presets,
    sanitize_custom_presets,
    save_custom_preset,
)
from ...core.url_utils import detect_platform_label, normalize_and_dedupe_urls
from ...core.version import DEVELOPMENT_BUILD_LABEL
from ...download.model import DownloadJob, JobStatus
from ...preview.metadata import download_thumbnail_bytes
from ...services.cookies import inspect_netscape_cookie_file
from .clipboard_watcher import SmartClipboardWatcher
from .queue_log_panel import QueueAndLogPanel
from .controls import (
    AdvancedOptionsDrawer,
    AnimatedToggleSwitch,
    NavigationRail,
    QueueItemDelegate,
    QueueRestoreBanner,
    _escape_qt_amp,
)
from .frameless import CustomTitleBar, FramelessMainWindow
from .playlist_picker_dialog import PlaylistPickerDialog
from .dialogs import (
    AboutDialog, BatchRecoveryDialog, DeepMediaInspectorDialog, DownloadPlanDialog,
    ErrorAlertDialog, FontPreferencesDialog, HelpCenterDialog, KeyBindingsDialog, LibraryDialog,
    LinkHistoryDialog, OptionalToolchainsWidget, PowerCountdownDialog, SubtitleLanguagesDialog, SupportedPlatformsDialog,
    ThemePreferencesDialog, UpdateCheckDialog,
    _build_batch_recovery_report_compat, _format_batch_recovery_text_compat,
)
from ...services.i18n import SUPPORTED_LANGUAGES, i18n, t
from ...services.power import SleepInhibitor
from .icons import app_window_icon, media_placeholder_pixmap, themed_icon, tray_status_icon
from .theme import (
    BASE_FONT_SIZE, THEME_PRESETS, _contrast_ratio, apply_theme, build_incognito_theme,
    normalize_theme, set_stylesheet_if_changed, sync_widget_tree_palettes, theme_name, theme_palette_tokens,
)
from .widgets import TransferStatusBar, detach_running_worker
from .update_banner import UpdateBanner
from .plugins_page import PluginsPage, StorageDependenciesWidget

logger = logging.getLogger(__name__)


def _default_plugins_root_dir() -> Path:
    env_override = os.environ.get("AMEBA_PLUGINS_DIR", "").strip()
    if env_override:
        return Path(env_override)
    cfg_override = get_active_config_dir_override()
    if cfg_override:
        return Path(cfg_override) / "plugins_host"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "AMEBA_Studio"
        return Path.home() / "AppData" / "Local" / "AMEBA_Studio"
    return Path.home() / ".local" / "share" / "AMEBA_Studio"


def _resolve_cache_policy():
    """Return ``(CacheMode, CachePolicyManager)`` when ``core.cache_policy`` is available."""
    try:
        from ...core.cache_policy import CacheMode, get_cache_policy

        return CacheMode, get_cache_policy()
    except ImportError:
        return None, None

_SPONSORBLOCK_CATEGORY_SPECS = (
    ("sponsor", "advanced.sb_cat_sponsor", "Sponsor"),
    ("intro", "advanced.sb_cat_intro", "Intro"),
    ("outro", "advanced.sb_cat_outro", "Outro"),
    ("selfpromo", "advanced.sb_cat_selfpromo", "Self-Promo"),
    ("interaction", "advanced.sb_cat_interaction", "Interaction"),
    ("music_offtopic", "advanced.sb_cat_music_offtopic", "Non-Music"),
    ("preview", "advanced.sb_cat_preview", "Preview"),
    ("filler", "advanced.sb_cat_filler", "Filler"),
)

COMPACT_PREVIEW_WIDTH = 240
COMPACT_PREVIEW_HEIGHT = 135
LARGE_PREVIEW_WIDTH = 264
LARGE_PREVIEW_HEIGHT = 148


def _strip_trailing_colon(text: str) -> str:
    """Strip trailing ASCII or fullwidth colon from compact Bento field labels."""
    return str(text or "").strip().rstrip(":：").strip()


class _PageStackTabAdapter(QObject):
    """Compatibility adapter bridging QTabWidget-style callers to page_stack + NavigationRail."""

    def __init__(self, window, page_stack: QStackedWidget, nav_rail: NavigationRail):
        super().__init__(window)
        self._window = window
        self._stack = page_stack
        self._nav_rail = nav_rail
        self._titles: dict[int, str] = {}
        self._icons: dict[int, QIcon] = {}

    def count(self) -> int:
        return self._stack.count()

    def currentIndex(self) -> int:
        return self._stack.currentIndex()

    def setCurrentIndex(self, index: int) -> None:
        self._window.set_active_page(index)

    def currentWidget(self) -> QWidget | None:
        return self._stack.currentWidget()

    def setCurrentWidget(self, widget: QWidget) -> None:
        idx = self._stack.indexOf(widget)
        if idx >= 0:
            self._window.set_active_page(idx)

    def widget(self, index: int) -> QWidget | None:
        return self._stack.widget(index)

    def indexOf(self, widget: QWidget) -> int:
        return self._stack.indexOf(widget)

    def tabText(self, index: int) -> str:
        return self._titles.get(index, "")

    def setTabText(self, index: int, text: str) -> None:
        self._titles[index] = _escape_qt_amp(text)

    def tabIcon(self, index: int) -> QIcon:
        return self._icons.get(index, QIcon())

    def setTabIcon(self, index: int, icon: QIcon) -> None:
        self._icons[index] = icon if isinstance(icon, QIcon) else QIcon()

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
            from ...preview.service import fetch_preview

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
            _cm, _policy = _resolve_cache_policy()
            if _policy is not None and _policy.is_private():
                options["cachedir"] = False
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



def _kill_own_ffmpeg_children():
    """Lazily invoke ``download.engine.kill_own_ffmpeg_children`` without startup/close import cost."""
    if "ggu_vdod.download.engine" not in sys.modules:
        return None
    from ...download.engine import kill_own_ffmpeg_children

    return kill_own_ffmpeg_children()


def expand_playlist_urls(*args, **kwargs):
    """Lazily invoke ``download.engine.expand_playlist_urls`` without startup import cost."""
    from ...download.engine import expand_playlist_urls as _expand_playlist_urls

    return _expand_playlist_urls(*args, **kwargs)


class QtDownloadWorker(QThread):
    """Thin Qt adapter: owns a DownloadEngine and maps its events to signals."""
    log_emitted = Signal(str)
    progress_updated = Signal(dict)
    aggregate_progress_updated = Signal(dict)
    queue_snapshot_updated = Signal(list)
    status_updated = Signal(str)
    items_planned = Signal(list)  # list of (title, url) after playlist expansion
    item_started = Signal(str, int, int)
    item_finished = Signal(str, bool, str, object)
    error_occurred = Signal(str, str)
    queue_completed = Signal(int, int)

    def __init__(
        self,
        urls,
        settings,
        parent=None,
        *,
        archive_db=None,
        archive_db_path=None,
        on_queue_snapshot=None,
    ):
        super().__init__(parent)
        self.urls = list(urls)
        self.settings = dict(settings or {})
        self.cancelled = False
        self._current_index = 0
        self._current_url = ""
        self.expanded_items = []
        self._caller_on_queue_snapshot = on_queue_snapshot
        worker = self

        def _emit_item_finished(url, succeeded, format_type, result):
            worker.item_finished.emit(
                url,
                bool(succeeded),
                str(format_type or worker.settings.get("format", "video")),
                dict(result) if isinstance(result, dict) else {},
            )

        def _emit_queue_snapshot(jobs):
            snap_list = [
                job.snapshot() if hasattr(job, "snapshot") else dict(job)
                for job in (jobs or ())
            ]
            worker.queue_snapshot_updated.emit(snap_list)
            if worker._caller_on_queue_snapshot is not None:
                worker._caller_on_queue_snapshot(jobs)

        from ...download.engine import DownloadEngine

        class _Engine(DownloadEngine):
            def _on_item_started(self, url, index, total):
                worker._current_index = index
                worker._current_url = url
                worker.item_started.emit(url, index, total)

        import inspect
        engine_params = inspect.signature(DownloadEngine.__init__).parameters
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
        if "archive_db" in engine_params and archive_db is not None:
            engine_kwargs["archive_db"] = archive_db
        if "archive_db_path" in engine_params and archive_db_path is not None:
            engine_kwargs["archive_db_path"] = archive_db_path
        if "on_queue_snapshot" in engine_params:
            engine_kwargs["on_queue_snapshot"] = _emit_queue_snapshot
        if "on_aggregate_progress" in engine_params:
            engine_kwargs["on_aggregate_progress"] = self.aggregate_progress_updated.emit
        if "on_item_finished" in engine_params:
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

    def pause_job(self, job_id: str) -> bool:
        return bool(self.engine.pause_job(job_id))

    def resume_job(self, job_id: str) -> bool:
        return bool(self.engine.resume_job(job_id))

    def pause_all(self) -> int:
        return int(self.engine.pause_all())

    def resume_all(self) -> int:
        return int(self.engine.resume_all())

    def move_job_to_top(self, job_id: str) -> bool:
        return bool(self.engine.move_job_to_top(job_id))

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


class RadialThemeTransitionOverlay(QWidget):
    """60fps radial-out theme reveal overlay using QVariantAnimation + OddEvenFill."""

    def __init__(
        self,
        parent: QWidget,
        before_pixmap: QPixmap,
        origin: QPoint | None = None,
        *,
        duration_ms: int = 380,
        ring_color: str | QColor | None = "#9B7BFF",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("RadialThemeTransitionOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setGeometry(parent.rect())
        self._before_pixmap = before_pixmap
        w = max(1, parent.width())
        h = max(1, parent.height())
        self._origin = origin if origin is not None else QPoint(w // 2, h // 2)
        self._radius = 0.0
        max_r = max(
            math.hypot(self._origin.x(), self._origin.y()),
            math.hypot(w - self._origin.x(), self._origin.y()),
            math.hypot(self._origin.x(), h - self._origin.y()),
            math.hypot(w - self._origin.x(), h - self._origin.y()),
            math.hypot(w / 2.0, h / 2.0),
        )
        self._max_radius = float(max_r)
        self._ring_color = QColor(ring_color) if ring_color else QColor()
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(float(max_r))
        self._anim.setDuration(max(1, int(duration_ms)))
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_value_changed)
        self._anim.finished.connect(self._on_finished)
        self.show()
        self.raise_()
        self._anim.start()

    def _on_value_changed(self, val) -> None:
        try:
            self._radius = float(val)
        except (TypeError, ValueError):
            self._radius = 0.0
        self.update()

    def _on_finished(self) -> None:
        self.hide()
        self.deleteLater()

    def paintEvent(self, event) -> None:
        if self._before_pixmap.isNull():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.save()
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.OddEvenFill)
        path.addRect(QRectF(self.rect()))
        path.addEllipse(QPointF(self._origin), self._radius, self._radius)
        painter.setClipPath(path)
        painter.drawPixmap(0, 0, self._before_pixmap)
        painter.restore()

        if self._radius > 1.0 and self._ring_color.isValid():
            progress = min(1.0, max(0.0, self._radius / max(1.0, self._max_radius)))
            fade = max(0.0, 1.0 - (progress * progress) * 0.55)
            glow_col = QColor(self._ring_color)
            glow_col.setAlpha(round(56 * fade))
            edge_col = QColor(self._ring_color)
            edge_col.setAlpha(round(185 * fade))
            center = QPointF(self._origin)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(glow_col, 4.0))
            painter.drawEllipse(center, self._radius, self._radius)
            painter.setPen(QPen(edge_col, 1.5))
            painter.drawEllipse(center, self._radius, self._radius)
        painter.end()


_CORE_PLUGIN_PAGE_INDEX: dict[str, int] = {
    "ameba.downloader": 0,
    "ameba.converter": 3,
    "ameba.images": 4,
}


def _localized_plugin_title(manifest: PluginManifest) -> str:
    """Resolve a plugin manifest's display title for the active UI language."""
    try:
        lang = str(i18n.get_active_language() or "en").strip().lower()
    except Exception:
        lang = "en"
    if manifest.i18n:
        for cand in (lang, lang.split("-")[0], "en"):
            loc_map = manifest.i18n.get(cand)
            if isinstance(loc_map, dict) and loc_map.get("name"):
                return str(loc_map["name"])
    return str(manifest.name or manifest.id)


class QtMainWindow(FramelessMainWindow):
    """Production PySide6 MainWindow for GGU_VDOD with frameless single-viewport workspace."""

    _plugin_host_event_signal = Signal(str, str, object)

    def __init__(
        self,
        settings=None,
        persist_settings=True,
        *,
        deps_base_dir: Path | str | None = None,
        plugins_base_dir: Path | str | None = None,
        bundled_plugins_dir: Path | str | None = None,
        dep_manager: DependencyManager | None = None,
        plugin_host: PluginHost | None = None,
        ameba_ipc_pipe: str | None = None,
    ):
        super().__init__()
        self._ameba_ipc_pipe: str | None = (
            str(ameba_ipc_pipe).strip() or None if ameba_ipc_pipe else None
        )
        self.settings_manager = settings_manager
        if settings is None:
            self._config = settings_manager.snapshot()
        else:
            self._config = dict(settings)
        self._persist_settings = persist_settings
        self._owns_dep_manager = dep_manager is None
        self._owns_plugin_host = plugin_host is None
        self._cache_mode_cls, self._cache_policy = _resolve_cache_policy()
        self._cache_policy_connected = False
        self._private_mode_active = self._is_private_mode()
        self._private_runtime_dir: Path | None = None

        if self._private_mode_active and (
            (dep_manager is None and deps_base_dir is None)
            or (plugin_host is None and plugins_base_dir is None)
        ):
            self._private_runtime_dir = Path(
                tempfile.mkdtemp(prefix="ameba_private_runtime_")
            )

        if dep_manager is not None:
            self.dep_manager = dep_manager
        else:
            resolved_deps_dir = deps_base_dir
            if resolved_deps_dir is None:
                if self._private_runtime_dir is not None:
                    resolved_deps_dir = self._private_runtime_dir / "deps"
                else:
                    env_deps = os.environ.get("AMEBA_DEPS_DIR", "").strip()
                    if env_deps:
                        resolved_deps_dir = Path(env_deps)
                    else:
                        cfg_override = get_active_config_dir_override()
                        if cfg_override:
                            resolved_deps_dir = Path(cfg_override) / "deps"
            self.dep_manager = DependencyManager(base_dir=resolved_deps_dir)
        set_active_dep_manager(self.dep_manager)
        try:
            self.dep_manager.sweep_stale()
        except Exception as exc:
            logger.debug("Startup dep_manager.sweep_stale() failed: %s", exc)

        if plugin_host is not None:
            self.plugin_host = plugin_host
        else:
            if plugins_base_dir is not None:
                plugins_root = Path(plugins_base_dir)
            elif self._private_runtime_dir is not None:
                plugins_root = self._private_runtime_dir / "plugins_host"
            else:
                plugins_root = _default_plugins_root_dir()
            resolved_bundled_dir = (
                Path(bundled_plugins_dir)
                if bundled_plugins_dir is not None
                else resolve_default_bundled_plugins_dir()
            )
            self.plugin_host = PluginHost(
                plugins_dir=plugins_root / "plugins",
                plugin_data_dir=plugins_root / "plugin_data",
                state_store=PluginStateStore.for_base_dir(plugins_root),
                catalog=PluginCatalog(cache_dir=plugins_root),
                dep_manager=self.dep_manager,
                locale_getter=lambda: i18n.get_active_language(),
                bundled_plugins_dir=resolved_bundled_dir,
            )
            try:
                self.plugin_host.activate_enabled()
            except Exception as exc:
                logger.debug("Startup plugin_host.activate_enabled() failed: %s", exc)

        self._dynamic_plugin_pages: dict[str, QWidget] = {}
        self._dynamic_plugin_loaded: set[str] = set()
        self._plugin_command_map: dict[str, CommandEntry] = {}
        self._pending_plugin_crash_notice: str = ""
        self._plugin_host_event_signal.connect(
            self._handle_plugin_host_event,
            Qt.ConnectionType.AutoConnection,
        )
        self._plugin_host_listener = self._on_plugin_host_event_raw
        self.plugin_host.subscribe(self._plugin_host_listener)
        self._archive_db_path = self._resolve_archive_db_path()
        self.archive_db = None if self._private_mode_active else ArchiveDB(self._archive_db_path)
        self._pending_restore_jobs = []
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
        self._queue_job_ids = {}
        self._queue_final_files: dict[str, str] = {}
        self._active_queue_url = ""
        self._queue_paused = False
        self._last_run_cancelled = False
        self._active_power_dialog = None
        self._current_preview_data = None
        self._active_preset_id = ""
        self._applying_preset = False
        self._restoring_settings = False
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
        self._current_preview_pixmap = None

        self._batch_urls = []
        self._batch_previews = {}
        self._current_batch_idx = 0
        self._ghost_step = 0

        self._ghost_timer = QTimer(self)
        self._ghost_timer.setInterval(180)
        self._ghost_timer.timeout.connect(self._on_ghost_pulse)

        self._pending_transfer_state = None
        self._pending_queue_progress = {}
        self._last_transfer_flush_at = 0.0
        self._last_queue_flush_at = 0.0
        self._progress_flush_timer = QTimer(self)
        self._progress_flush_timer.setSingleShot(True)
        self._progress_flush_timer.setInterval(100)
        self._progress_flush_timer.timeout.connect(self._flush_pending_progress)

        self._queue_snapshot_timer = QTimer(self)
        self._queue_snapshot_timer.setSingleShot(True)
        self._queue_snapshot_timer.setInterval(250)
        self._queue_snapshot_timer.timeout.connect(self._persist_queue_snapshot_now)

        self.zoom_percent = clamp_zoom_percent(self._config.get("zoom_percent", ZOOM_DEFAULT_PERCENT))
        self.base_font_size = self._clamp_font_size(self._config.get("font_size", BASE_FONT_SIZE))
        self.font_family = self._config.get("font_family") or "Segoe UI"

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(500)
        self._preview_timer.timeout.connect(self._start_preview)

        self.setWindowTitle(APP_NAME)
        self.resize(1280, 760)
        self.setMinimumSize(980, 620)
        self.setAcceptDrops(True)

        self._inline_toast = None
        self._inline_toast_timer = QTimer(self)
        self._inline_toast_timer.setSingleShot(True)
        self._inline_toast_timer.setInterval(3500)
        self._inline_toast_timer.timeout.connect(self._hide_inline_toast)

        self.title_bar = CustomTitleBar(self)
        self.setTitleBar(self.title_bar)
        self.title_bar.theme_selected.connect(self._on_title_theme_selected)
        self.update_btn = self.title_bar.update_btn
        self.update_btn.setText("")
        self.update_btn.setToolTip(t("home.update_btn", "Check for Updates"))
        self.update_btn.clicked.connect(self._check_for_updates_clicked)

        self.private_top_hairline = QFrame(self)
        self.private_top_hairline.setObjectName("PrivateTopHairline")
        self.private_top_hairline.setFrameShape(QFrame.Shape.NoFrame)
        self.private_top_hairline.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.private_top_hairline.setStyleSheet(
            "QFrame#PrivateTopHairline {"
            " background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
            " stop:0 rgba(155, 123, 255, 0.20), stop:0.5 #9B7BFF, stop:1 rgba(155, 123, 255, 0.20));"
            " border: none; min-height: 2px; max-height: 2px;"
            "}"
        )
        self.private_top_hairline.setFixedHeight(0)
        self.private_top_hairline.setVisible(False)

        self._private_preview_urls: set[str] = set()
        self._current_preview_is_private = False
        self._private_queue_urls: set[str] = set()
        self._pre_private_log_entries = None
        self._theme_transition_overlay = None
        self._account_widget = None
        self._test_inbox_widget = None
        self._converter_widget = None
        self._images_widget = None
        self._plugins_widget = None
        self._lazy_placeholders: dict[int, QWidget] = {}
        self._dirty_theme_pages: set[int] = set()
        self._dirty_locale_pages: set[int] = set()
        self._build_private_mode_header_button()

        self._build_menu()
        self._build_content()
        self._setup_command_palette_shortcuts()
        self.clipboard_watcher = SmartClipboardWatcher(
            self,
            enabled=bool(self._config.get("clipboard_watcher_enabled", False)),
            auto_start=bool(self._config.get("clipboard_auto_start", False)),
        )
        self.clipboard_watcher.queue_requested.connect(self._on_clipboard_queue_requested)
        self.clipboard_watcher.download_requested.connect(self._on_clipboard_download_requested)
        self._init_tray_icon()
        self._restore_settings()
        self._connect_ui()
        self._bind_core_plugin_instances()
        self._sync_plugin_workspace_tabs()
        self._apply_preferences()
        self.center_on_screen()
        self._check_unfinished_queue_on_startup()
        if self._cache_policy is not None and hasattr(self._cache_policy, "mode_changed"):
            try:
                self._cache_policy.mode_changed.connect(self._on_cache_mode_changed)
                self._cache_policy_connected = True
            except Exception as exc:
                logger.debug("Could not connect QtMainWindow cache_policy signal: %s", exc)
        self._sync_private_mode_ui()
        self._i18n_connected = False
        try:
            i18n.language_changed.connect(self._retranslate_ui)
            self._i18n_connected = True
        except Exception as exc:
            logger.debug("Could not connect QtMainWindow i18n signal: %s", exc)

    def _is_private_mode(self) -> bool:
        policy = getattr(self, "_cache_policy", None)
        if policy is None:
            return False
        try:
            return bool(policy.is_private())
        except Exception:
            return False

    def _should_persist_history(self) -> bool:
        policy = getattr(self, "_cache_policy", None)
        if policy is None:
            return True
        try:
            return bool(policy.should_persist_history())
        except Exception:
            return True

    def _build_private_mode_header_button(self) -> None:
        tb = getattr(self, "title_bar", None)
        if tb is None:
            return
        btn = QToolButton(tb)
        btn.setObjectName("PrivateModePillBtn")
        btn.setCheckable(True)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        btn.setIconSize(QSize(16, 16))
        btn.setFixedSize(32, 28)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setText("")
        btn.setAccessibleName(t("private_mode.pill_label", "Incognito"))
        btn.setToolTip(t("private_mode.tooltip", "Incognito mode — RAM-only, no cache saved"))
        btn.toggled.connect(self._on_private_mode_toggled)
        self.private_mode_btn = btn

        layout = getattr(tb, "hBoxLayout", None) or tb.layout()
        if layout is not None:
            idx = layout.indexOf(tb.theme_combo)
            if idx >= 0:
                layout.insertWidget(idx, btn, 0, Qt.AlignmentFlag.AlignVCenter)
            else:
                layout.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)

    def _on_private_mode_toggled(self, checked: bool) -> None:
        policy = getattr(self, "_cache_policy", None)
        if policy is None:
            self._on_cache_mode_changed("private" if checked else "normal")
            return
        target = (
            (self._cache_mode_cls.PRIVATE if checked else self._cache_mode_cls.NORMAL)
            if self._cache_mode_cls is not None
            else ("private" if checked else "normal")
        )
        policy.set_mode(target)

    def _active_theme_colors(self, theme=None) -> dict[str, str]:
        """Return normalized active theme dict, applying ``build_incognito_theme`` in Private Mode."""
        base_theme = normalize_theme(self._config.get("theme_colors") if theme is None else theme)
        if theme is None and self._is_private_mode():
            return build_incognito_theme(base_theme)
        return base_theme

    def _set_widget_private_mode(self, widget, is_private: bool) -> None:
        """Set dynamic ``privateMode`` QSS property and re-polish *widget* cleanly."""
        if widget is None or not _is_qt_valid(widget):
            return
        prop_val = "true" if is_private else "false"
        if widget.property("privateMode") != prop_val:
            widget.setProperty("privateMode", prop_val)
            style = widget.style()
            if style is not None:
                style.unpolish(widget)
                style.polish(widget)
            widget.update()

    def _sync_private_top_hairline(self, is_private: bool) -> None:
        """Show the 2px top-edge stealth hairline only while ``CacheMode.PRIVATE`` is active."""
        hairline = getattr(self, "private_top_hairline", None)
        if hairline is None or not _is_qt_valid(hairline):
            return
        if is_private:
            hairline.setFixedHeight(2)
            hairline.setGeometry(0, 0, max(1, self.width()), 2)
            hairline.setVisible(True)
            hairline.raise_()
        else:
            hairline.setVisible(False)
            hairline.setFixedHeight(0)

    def _on_cache_mode_changed(self, mode) -> None:
        if not _is_qt_valid(self):
            return
        is_private = (
            mode == self._cache_mode_cls.PRIVATE
            if self._cache_mode_cls is not None and isinstance(mode, self._cache_mode_cls)
            else str(mode).strip().lower().endswith("private")
        )
        changed = is_private != self._private_mode_active
        prev_overlay = getattr(self, "_theme_transition_overlay", None)
        if prev_overlay is not None and _is_qt_valid(prev_overlay):
            try:
                prev_overlay._anim.stop()
            except Exception:
                pass
            prev_overlay.hide()
            prev_overlay.deleteLater()
            self._theme_transition_overlay = None

        before_pixmap = QPixmap()
        origin = None
        if changed and self.isVisible():
            try:
                before_pixmap = self.grab()
            except Exception:
                before_pixmap = QPixmap()
            btn = getattr(self, "private_mode_btn", None)
            if btn is not None and btn.isVisible():
                origin = btn.mapTo(self, btn.rect().center())
            else:
                origin = self.rect().center()

        if is_private and not self._private_mode_active:
            self._private_mode_active = True
            self._pre_private_log_entries = (
                list(self.log_buffer.entries()) if hasattr(self, "log_buffer") else None
            )
            self._private_preview_urls.clear()
            self._current_preview_is_private = False
            self._private_queue_urls.clear()
        elif not is_private and self._private_mode_active:
            self._private_mode_active = False
            if self.archive_db is None:
                self.archive_db = ArchiveDB(self._archive_db_path)
            self._clear_private_session_ui_state()

        self._sync_private_mode_ui()
        if changed:
            self._apply_ui_theme()
            self._sync_private_top_hairline(self._private_mode_active)
            if not before_pixmap.isNull():
                self._theme_transition_overlay = RadialThemeTransitionOverlay(
                    self,
                    before_pixmap,
                    origin,
                    duration_ms=380,
                    ring_color="#9B7BFF",
                )

    def _clear_private_session_ui_state(self) -> None:
        """Clear Private-session RAM previews, logs, and non-active queue entries without touching outputs."""
        for url in list(self._private_preview_urls):
            self._batch_previews.pop(url, None)
        if self._current_preview_is_private or (
            self._current_preview_url() and self._current_preview_url() in self._private_preview_urls
        ):
            self._clear_preview()
        self._private_preview_urls.clear()
        self._current_preview_is_private = False

        if self._pre_private_log_entries is not None and hasattr(self, "log_buffer"):
            saved_entries = list(self._pre_private_log_entries)
            self.log_buffer.clear()
            lock = getattr(self.log_buffer, "_lock", None)
            entries_deque = getattr(self.log_buffer, "_entries", None)
            if lock is not None and entries_deque is not None:
                with lock:
                    entries_deque.extend(saved_entries)
            self._set_log_filter(getattr(self, "_active_log_filter", "all"))
        self._pre_private_log_entries = None

        if self._private_queue_urls and hasattr(self, "queue_table"):
            private_urls = set(self._private_queue_urls)
            worker_active = bool(self._download_worker is not None and self._download_worker.isRunning())
            for row in range(self.queue_table.rowCount() - 1, -1, -1):
                url = self._row_url(row)
                if url not in private_urls:
                    continue
                status_item = self.queue_table.item(row, 2)
                role = str(status_item.data(Qt.ItemDataRole.UserRole) or "").strip().lower() if status_item else ""
                if worker_active and role in ("downloading", "queued", "paused"):
                    continue
                self.queue_table.removeRow(row)
            self._rebuild_queue_row_indices()
            self._failed_this_run = [
                entry for entry in self._failed_this_run
                if (entry.get("url") if isinstance(entry, dict) else "") not in private_urls
            ]
            for url in private_urls:
                self._failed_by_url.pop(url, None)
            self._update_dock_counts()
            self._private_queue_urls.clear()

        conv = getattr(self, "_converter_widget", None)
        if conv is not None and hasattr(conv, "clear_private_session_state"):
            conv.clear_private_session_state()
        imgs = getattr(self, "_images_widget", None)
        if imgs is not None and hasattr(imgs, "clear_private_session_state"):
            imgs.clear_private_session_state()

    def _sync_private_mode_ui(self, theme=None) -> None:
        is_private = self._is_private_mode()
        self._private_mode_active = is_private

        btn = getattr(self, "private_mode_btn", None)
        if btn is not None:
            with QSignalBlocker(btn):
                btn.setChecked(is_private)
            if is_private:
                btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                btn.setText(t("private_mode.pill_label", "Incognito"))
            else:
                btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                btn.setText("")
            btn.setToolTip(
                t("private_mode.tooltip", "Incognito mode — RAM-only, no cache saved")
            )

        for target in (
            getattr(self, "_root_shell", None),
            getattr(self, "url_card", None),
            getattr(self, "preview_card", None),
            getattr(self, "lower_dock", None),
            btn,
        ):
            self._set_widget_private_mode(target, is_private)

        self._sync_private_top_hairline(is_private)

        status_bar = getattr(self, "transfer_status", None)
        if status_bar is not None and hasattr(status_bar, "set_private_mode"):
            status_bar.set_private_mode(is_private)

        self._refresh_private_mode_theme(theme)

    def _refresh_private_mode_theme(self, theme=None) -> None:
        resolved = self._active_theme_colors(theme)
        is_private = self._is_private_mode()
        tokens = theme_palette_tokens(resolved)

        btn = getattr(self, "private_mode_btn", None)
        if btn is not None:
            if is_private:
                btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                btn.setText(t("private_mode.pill_label", "Incognito"))
                btn.setIcon(themed_icon("incognito", theme=resolved, color="#F3E8FF", size=16))
                btn.setMinimumSize(0, 28)
                btn.setMaximumSize(16777215, 28)
                btn.setFixedHeight(28)
                set_stylesheet_if_changed(
                    btn,
                    "QToolButton#PrivateModePillBtn {"
                    " background: rgba(155, 123, 255, 0.22); color: #F3E8FF;"
                    " border: 1px solid #9B7BFF; border-radius: 7px;"
                    " padding: 0px 10px; min-height: 26px; max-height: 26px;"
                    " font-weight: 600;"
                    "}"
                    "QToolButton#PrivateModePillBtn:hover {"
                    f" background: rgba(155, 123, 255, 0.30); border-color: {tokens['accent_hover']}; color: #F3E8FF;"
                    "}"
                )
                btn.adjustSize()
            else:
                bg = tokens["surface_2"]
                hover_bg = tokens["surface_hover"]
                border_col = tokens["border"]
                border_hover = tokens["border_strong"]
                fg = tokens["muted"]
                if _contrast_ratio(QColor(bg), QColor(fg)) < 4.5:
                    fg = tokens["text"]
                btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                btn.setText("")
                btn.setIcon(themed_icon("incognito", theme=resolved, color=fg, size=16))
                btn.setFixedSize(32, 28)
                set_stylesheet_if_changed(
                    btn,
                    f"QToolButton#PrivateModePillBtn {{"
                    f" background: {bg}; color: {fg};"
                    f" border: 1px solid {border_col}; border-radius: 7px;"
                    f" padding: 0px; min-width: 30px; max-width: 30px; min-height: 26px; max-height: 26px;"
                    f"}}"
                    f"QToolButton#PrivateModePillBtn:hover {{"
                    f" background: {hover_bg}; border-color: {border_hover}; color: {tokens['text']};"
                    f"}}"
                )

    def center_on_screen(self) -> None:
        """Clamp window dimensions to 88% of screen availableGeometry and strictly center."""
        app = QApplication.instance()
        screen = self.screen() or (app.primaryScreen() if app is not None else None)
        if screen is None:
            return
        avail = screen.availableGeometry()
        if avail.width() <= 0 or avail.height() <= 0:
            return
        w = min(max(self.width(), 1280), int(avail.width() * 0.88))
        h = min(max(self.height(), 780), int(avail.height() * 0.88))
        if w > 0 and h > 0:
            self.resize(w, h)
        frame = self.frameGeometry()
        frame.moveCenter(avail.center())
        self.move(frame.topLeft())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_private_top_hairline(bool(getattr(self, "_private_mode_active", False)))
        self._sync_preview_image_size()
        drawer = getattr(self, "advanced_drawer", None)
        if drawer is not None:
            drawer.sync_geometry()
        if getattr(self, "_inline_toast", None) is not None and self._inline_toast.isVisible():
            self._position_inline_toast()
        trans = getattr(self, "_theme_transition_overlay", None)
        if trans is not None and trans.isVisible():
            trans.setGeometry(self.rect())

    def _build_menu(self):
        menubar = self.title_bar.menu_bar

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

        self.import_bookmarks_act = QAction(
            t("menu.import_bookmarks", "Import browser bookmarks (.html)..."), self
        )
        self.import_bookmarks_act.triggered.connect(self._import_bookmarks_html)
        self.file_menu.addAction(self.import_bookmarks_act)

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

        # Edit Menu (no icons on checkable toggle items)
        self.edit_menu = menubar.addMenu(t("menu.edit", "Edit"))
        self.undo_act = QAction(t("menu.undo", "Undo"), self)
        self.undo_act.setShortcut(QKeySequence.StandardKey.Undo)
        self.undo_act.triggered.connect(lambda: self._edit_focused("undo"))
        self.edit_menu.addAction(self.undo_act)

        self.redo_act = QAction(t("menu.redo", "Redo"), self)
        self.redo_act.setShortcut(QKeySequence.StandardKey.Redo)
        self.redo_act.triggered.connect(lambda: self._edit_focused("redo"))
        self.edit_menu.addAction(self.redo_act)

        self.edit_menu.addSeparator()
        self.cut_act = QAction(t("menu.cut", "Cut"), self)
        self.cut_act.setShortcut(QKeySequence.StandardKey.Cut)
        self.cut_act.triggered.connect(lambda: self._edit_focused("cut"))
        self.edit_menu.addAction(self.cut_act)

        self.copy_act = QAction(t("menu.copy", "Copy"), self)
        self.copy_act.setShortcut(QKeySequence.StandardKey.Copy)
        self.copy_act.triggered.connect(lambda: self._edit_focused("copy"))
        self.edit_menu.addAction(self.copy_act)

        self.paste_act = QAction(t("menu.paste", "Paste"), self)
        self.paste_act.setShortcut(QKeySequence.StandardKey.Paste)
        self.paste_act.triggered.connect(lambda: self._edit_focused("paste"))
        self.edit_menu.addAction(self.paste_act)

        self.select_all_act = QAction(t("menu.select_all", "Select all"), self)
        self.select_all_act.setShortcut(QKeySequence.StandardKey.SelectAll)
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

        self.edit_menu.addSeparator()
        self.audio_alerts_act = QAction(
            _escape_qt_amp(t("settings.audio_alerts", "Audio Error & Completion Alerts")), self
        )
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

        self.clipboard_watcher_act = QAction(t("menu.clipboard_watcher", "Smart Clipboard Watcher"), self)
        self.clipboard_watcher_act.setCheckable(True)
        self.clipboard_watcher_act.setChecked(bool(self._config.get("clipboard_watcher_enabled", False)))
        self.clipboard_watcher_act.setToolTip(
            t("clipboard.indicator_tooltip", "Smart Clipboard Watcher active — monitoring copied media URLs")
        )
        self.clipboard_watcher_act.toggled.connect(self._on_clipboard_watcher_toggled)
        self.edit_menu.addAction(self.clipboard_watcher_act)

        self.edit_menu.addSeparator()
        self.restart_act = QAction(t("menu.restart", "Force restart application (reboot)"), self)
        self.restart_act.setShortcut(QKeySequence("Ctrl+Shift+`"))
        self.restart_act.setToolTip("Saves state, kills lingering background processes, and cleanly restarts the application.")
        self.restart_act.triggered.connect(self._force_restart_app)
        self.edit_menu.addAction(self.restart_act)

        # View Menu
        self.view_menu = menubar.addMenu(t("menu.view", "View"))
        self.toggle_sidebar_act = QAction(t("menu.toggle_sidebar", "Toggle sidebar"), self)
        self.toggle_sidebar_act.triggered.connect(self._toggle_sidebar)
        self.view_menu.addAction(self.toggle_sidebar_act)

        self.open_advanced_act = QAction(t("menu.open_advanced", "Advanced options..."), self)
        self.open_advanced_act.triggered.connect(lambda _checked=False: self._open_advanced_drawer())
        self.view_menu.addAction(self.open_advanced_act)

        self.download_plan_act = QAction(
            _escape_qt_amp(t("menu.download_plan", "Download Plan & Raw CLI...")), self
        )
        self.download_plan_act.triggered.connect(self._show_download_plan_dialog)
        self.view_menu.addAction(self.download_plan_act)

        self.command_palette_act = QAction(t("menu.command_palette", "Command Palette..."), self)
        self.command_palette_act.setShortcut(QKeySequence("Ctrl+K"))
        self.command_palette_act.triggered.connect(self._show_command_palette)
        self.view_menu.addAction(self.command_palette_act)

        self.focus_logs_act = QAction(t("menu.focus_logs", "Focus activity log"), self)
        self.focus_logs_act.triggered.connect(self._focus_activity_log)
        self.view_menu.addAction(self.focus_logs_act)

        self.developer_mode_act = QAction(t("menu.developer_mode", "Developer Mode"), self)
        self.developer_mode_act.setCheckable(True)
        self.developer_mode_act.setChecked(bool(self._config.get("developer_mode", False)))
        self.developer_mode_act.toggled.connect(self._on_developer_mode_toggled)
        self.view_menu.addAction(self.developer_mode_act)

        self.view_menu.addSeparator()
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

        # Language Selection Menu (no icons on language radio items)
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

        # Consolidated Help Menu (includes About & Uninstall)
        self.help_menu = menubar.addMenu(t("menu.help", "Help"))
        self.about_menu = self.help_menu
        self.help_center_act = QAction(t("menu.help_center", "Help center"), self)
        self.help_center_act.triggered.connect(self._show_help_dialog)
        self.help_menu.addAction(self.help_center_act)

        self.platforms_act = QAction(t("menu.platforms", "Supported platforms and extractors..."), self)
        self.platforms_act.triggered.connect(self._show_supported_platforms_dialog)
        self.help_menu.addAction(self.platforms_act)

        self.updates_act = QAction(
            _escape_qt_amp(t("menu.updates", "Check for updates & dependencies...")), self
        )
        self.updates_act.triggered.connect(self._show_updates_dialog)
        self.help_menu.addAction(self.updates_act)

        self.about_act = QAction(t("menu.about_app", "About AMEBA Studio"), self)
        self.about_act.triggered.connect(self._show_about_dialog)
        self.help_menu.addAction(self.about_act)

        self.help_menu.addSeparator()
        self.uninstall_act = QAction(t("menu.uninstall_app", "Uninstall AMEBA Studio..."), self)
        self.uninstall_act.setToolTip("Remove AMEBA Studio from this computer. Optionally wipe settings, sessions, and history.")
        self.uninstall_act.triggered.connect(self._run_uninstall_flow)
        self.help_menu.addAction(self.uninstall_act)

    def _build_content(self):
        root = QWidget(self)
        root.setObjectName("RootShell")
        root.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._root_shell = root
        main_vbox = QVBoxLayout(root)
        main_vbox.setContentsMargins(0, 0, 0, 0)
        main_vbox.setSpacing(0)

        # Update Banner
        self.update_banner = UpdateBanner(self)
        self.update_banner.download_requested.connect(self._start_update_download)
        self.update_banner.cancel_requested.connect(self._cancel_update_download)
        self.update_banner.install_requested.connect(self._launch_update)
        main_vbox.addWidget(self.update_banner)

        # Workspace Row: NavigationRail + Stacked Pages
        workspace_row = QHBoxLayout()
        workspace_row.setContentsMargins(0, 0, 0, 0)
        workspace_row.setSpacing(0)

        self.nav_rail = NavigationRail(self)
        self.nav_rail.page_selected.connect(self.set_active_page)
        self.nav_rail.advanced_requested.connect(lambda: self._open_advanced_drawer())
        workspace_row.addWidget(self.nav_rail, 0)

        self.page_stack = QStackedWidget(self)
        workspace_row.addWidget(self.page_stack, 1)
        main_vbox.addLayout(workspace_row, 1)

        # Page 0: Single-Viewport 3-Zone DownloaderPage inside content_scroll
        self.content_scroll = QScrollArea(self)
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)

        scroll_content = QWidget()
        layout = QVBoxLayout(scroll_content)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.queue_restore_banner = QueueRestoreBanner(self)
        self.queue_restore_banner.restore_requested.connect(self._restore_unfinished_queue)
        self.queue_restore_banner.dismiss_requested.connect(self._dismiss_unfinished_queue)
        layout.addWidget(self.queue_restore_banner)

        top_bento_row = QHBoxLayout()
        top_bento_row.setContentsMargins(0, 0, 0, 0)
        top_bento_row.setSpacing(12)

        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(12)
        self.url_card = self._build_url_input_card()
        self.preview_card = self._build_preview_card()
        self.lower_dock = self._build_lower_dock()
        left_col.addWidget(self.url_card, 0)
        left_col.addWidget(self.preview_card, 0)
        left_col.addWidget(self.lower_dock, 1)

        self.options_card = self._build_options_card()
        self.options_card.setFixedWidth(388)
        top_bento_row.addLayout(left_col, 1)
        top_bento_row.addWidget(self.options_card, 0)
        layout.addLayout(top_bento_row, 1)
        self.content_scroll.setWidget(scroll_content)

        # Stacked pages + lazy placeholders (indices 1..5 mount on first visit/access)
        self.page_stack.addWidget(self.content_scroll)
        for idx in (1, 2, 3, 4, 5):
            placeholder = QWidget(self.page_stack)
            placeholder.setObjectName(f"LazyPagePlaceholder_{idx}")
            self._lazy_placeholders[idx] = placeholder
            self.page_stack.addWidget(placeholder)

        self.main_tab_widget = _PageStackTabAdapter(self, self.page_stack, self.nav_rail)
        self.main_tab_widget.setTabText(0, t("nav.home", "Downloader Queue"))
        self.main_tab_widget.setTabText(1, t("nav.auth", "Account Sessions"))
        self.main_tab_widget.setTabText(2, t("nav.mailpit", "Local Test Inbox (Mailpit)"))
        self.main_tab_widget.setTabText(3, t("nav.converter", "Converter"))
        self.main_tab_widget.setTabText(4, t("nav.images", "Images"))
        self.main_tab_widget.setTabText(5, t("plugins.nav_label", "Plugins"))

        # 32px Status Bar
        self.transfer_status = TransferStatusBar(self)
        main_vbox.addWidget(self.transfer_status)

        self.setCentralWidget(root)

        # Slide-over Advanced Options Drawer
        self.advanced_drawer = AdvancedOptionsDrawer(self)
        self.complex_help_btn = self.advanced_drawer.drawer_help_btn
        self.advanced_drawer.help_requested.connect(self._show_complex_options_help)
        self.advanced_drawer.reset_requested.connect(self._reset_advanced_defaults)
        self.advanced_drawer.opened.connect(self._on_advanced_drawer_opened)
        self.advanced_drawer.closed.connect(self._on_advanced_drawer_closed)
        auth_page, convert_page, ffmpeg_page = self._build_advanced_drawer_pages()
        self.advanced_drawer.set_tab_contents(auth_page, convert_page, ffmpeg_page)
        self.advanced_drawer.sync_geometry()
        sync_widget_tree_palettes(self, self._config.get("theme_colors"))

    def _build_url_input_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("UrlInputCard")
        card.setAcceptDrops(True)
        card.setProperty("dragActive", "false")
        card.installEventFilter(self)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(16, 16, 16, 16)
        vbox.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(10)
        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)
        self.url_card_title_lbl = QLabel(t("home.url_card_title", "Media URLs"))
        self.url_card_title_lbl.setObjectName("sectionTitle")
        self.subtitle_lbl = QLabel(t("home.url_subtitle", "One URL per line — videos, audio, or playlists"))
        self.subtitle_lbl.setObjectName("muted")
        self.subtitle_lbl.setWordWrap(True)
        self.subtitle_lbl.hide()
        title_col.addWidget(self.url_card_title_lbl)

        self.paste_urls_btn = QPushButton(t("home.paste_btn", "Paste"))
        self.paste_urls_btn.setFixedHeight(32)
        self.paste_urls_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 20px; padding: 5px 12px; }")
        self.paste_urls_btn.setToolTip("Paste media URLs from the clipboard.")
        self.paste_urls_btn.clicked.connect(self._paste_urls_from_clipboard)

        self.clear_urls_btn = QPushButton(t("home.clear_btn", "Clear"))
        self.clear_urls_btn.setFixedHeight(32)
        self.clear_urls_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 20px; padding: 5px 12px; }")
        self.clear_urls_btn.setToolTip("Clear all links from the input box.")
        self.clear_urls_btn.clicked.connect(self._new_link_list)

        hdr.addLayout(title_col, 1)
        hdr.addWidget(self.paste_urls_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addWidget(self.clear_urls_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        vbox.addLayout(hdr)

        self.url_text = QPlainTextEdit()
        self.url_text.setObjectName("UrlInput")
        self.url_text.setAcceptDrops(True)
        self.url_text.installEventFilter(self)
        if self.url_text.viewport() is not None:
            self.url_text.viewport().setAcceptDrops(True)
            self.url_text.viewport().installEventFilter(self)
        self.url_text.setPlaceholderText(t("home.url_placeholder", "https://www.youtube.com/watch?v=..."))
        self.url_text.setFixedHeight(72)
        self.url_text.setToolTip("Paste or drop video/audio URLs or bookmark/playlist files here.")
        vbox.addWidget(self.url_text)
        return card

    def _build_preview_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("PreviewCard")
        card.setMinimumWidth(360)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(14, 12, 14, 12)
        vbox.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.preview_title_lbl = QLabel(t("home.preview_title", "Video preview"))
        self.preview_title_lbl.setObjectName("sectionTitle")
        hdr.addWidget(self.preview_title_lbl)
        hdr.addStretch(1)

        self.pick_playlist_btn = QPushButton(t("preview.pick_items_btn", "Pick Items..."))
        self.pick_playlist_btn.setObjectName("PickPlaylistBtn")
        self.pick_playlist_btn.setFixedHeight(30)
        self.pick_playlist_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 20px; padding: 4px 10px; }")
        self.pick_playlist_btn.setVisible(False)
        self.pick_playlist_btn.setEnabled(False)
        self.pick_playlist_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.pick_playlist_btn.setToolTip(
            t("preview.pick_items_tooltip", "Inspect playlist entries, filter Shorts, and pick specific items to queue.")
        )
        self.pick_playlist_btn.clicked.connect(lambda _checked=False: self._open_playlist_picker())

        self.prev_batch_btn = QPushButton("")
        self.prev_batch_btn.setFixedSize(30, 30)
        self.prev_batch_btn.setIconSize(QSize(16, 16))
        self.prev_batch_btn.setEnabled(False)
        self.prev_batch_btn.setToolTip(t("preview.prev", "Show preview for previous link in batch."))
        self.prev_batch_btn.clicked.connect(self._nav_prev_batch)

        self.batch_counter_lbl = QLabel(t("preview.item_counter", "Item 0 / 0", current=0, total=0))
        self.batch_counter_lbl.setMinimumWidth(72)
        self.batch_counter_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.batch_counter_lbl.setObjectName("muted")
        self.batch_counter_lbl.setStyleSheet("font-weight: 600; padding: 0 4px;")

        self.next_batch_btn = QPushButton("")
        self.next_batch_btn.setFixedSize(30, 30)
        self.next_batch_btn.setIconSize(QSize(16, 16))
        self.next_batch_btn.setEnabled(False)
        self.next_batch_btn.setToolTip(t("preview.next", "Show preview for next link in batch."))
        self.next_batch_btn.clicked.connect(self._nav_next_batch)

        hdr.addWidget(self.pick_playlist_btn)
        hdr.addWidget(self.prev_batch_btn)
        hdr.addWidget(self.batch_counter_lbl)
        hdr.addWidget(self.next_batch_btn)
        vbox.addLayout(hdr)

        body = QHBoxLayout()
        body.setSpacing(12)
        self.preview_image = QLabel(t("preview.no_preview", "No preview"))
        self.preview_image.setObjectName("previewImage")
        self.preview_image.setMinimumSize(COMPACT_PREVIEW_WIDTH, COMPACT_PREVIEW_HEIGHT)
        self.preview_image.setFixedSize(self._target_preview_size())
        self.preview_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._show_preview_placeholder()
        body.addWidget(self.preview_image, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(6)
        self.preview_title = QLabel(t("preview.title_placeholder", "Paste a link to preview it"))
        self.preview_title.setObjectName("sectionTitle")
        self.preview_title.setWordWrap(True)
        self.preview_details = QLabel(
            t("preview.details_placeholder", "Title, duration, uploader, and platform will appear here.")
        )
        self.preview_details.setObjectName("muted")
        self.preview_details.setWordWrap(True)
        self.preview_source = QLabel(t("preview.source_waiting", "Source: waiting for a link"))
        self.preview_source.setObjectName("muted")
        self.preview_source.setWordWrap(True)

        self._preview_chips_host = QWidget()
        self._preview_chips_host.setStyleSheet("background: transparent;")
        self._preview_chips_layout = QHBoxLayout(self._preview_chips_host)
        self._preview_chips_layout.setContentsMargins(0, 2, 0, 0)
        self._preview_chips_layout.setSpacing(6)
        self._preview_chips_host.setVisible(False)

        text_col.addWidget(self.preview_title)
        text_col.addWidget(self.preview_details)
        text_col.addWidget(self.preview_source)
        text_col.addWidget(self._preview_chips_host)
        text_col.addStretch(1)
        body.addLayout(text_col, 1)
        vbox.addLayout(body, 1)

        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.preview_status = QLabel(t("preview.waiting_status", "Waiting for a link"))
        self.preview_status.setObjectName("muted")
        self.preview_status.setWordWrap(True)

        self.download_thumbnail_btn = QPushButton(t("preview.download_thumb_btn", "Download thumbnail (HQ)"))
        self.download_thumbnail_btn.setFixedHeight(32)
        self.download_thumbnail_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 20px; padding: 5px 12px; }")
        self.download_thumbnail_btn.setEnabled(False)
        self.download_thumbnail_btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.download_thumbnail_btn.setToolTip("Save high-resolution thumbnail image for the previewed video.")
        self.download_thumbnail_btn.clicked.connect(self._download_thumbnail_file)

        footer.addWidget(self.preview_status, 1)
        footer.addWidget(self.download_thumbnail_btn, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        vbox.addLayout(footer)
        return card

    def _build_options_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("OptionsCard")
        card.setFixedWidth(388)
        card.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(16, 14, 16, 14)
        vbox.setSpacing(8)

        # Header: Download & Output + muted active summary
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.options_title_lbl = QLabel(t("home.options_title", "Download & Output"))
        self.options_title_lbl.setObjectName("sectionTitle")
        self.options_title_lbl.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.options_summary_lbl = QLabel("Best available · MP4")
        self.options_summary_lbl.setObjectName("muted")
        self.options_summary_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.options_summary_lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        hdr.addWidget(self.options_title_lbl, 0)
        hdr.addStretch(1)
        hdr.addWidget(self.options_summary_lbl, 0)
        vbox.addLayout(hdr)

        def _field_block(label_widget: QLabel, control_or_layout) -> QVBoxLayout:
            col = QVBoxLayout()
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(4)
            col.addWidget(label_widget)
            if isinstance(control_or_layout, QWidget):
                col.addWidget(control_or_layout)
            else:
                col.addLayout(control_or_layout)
            return col

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        # Row 0: Full-width Preset selector (36px)
        self.preset_lbl_widget = QLabel(_strip_trailing_colon(t("home.preset_lbl", "Preset")))
        self.preset_lbl_widget.setObjectName("muted")
        self.preset_combo = QComboBox()
        self.preset_combo.setObjectName("PresetCombo")
        self.preset_combo.setMinimumWidth(0)
        self.preset_combo.setFixedHeight(36)
        self.preset_combo.setStyleSheet("QComboBox { min-height: 22px; max-height: 22px; padding: 6px 26px 6px 10px; }")
        self.preset_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.preset_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        self.preset_combo.setMinimumContentsLength(14)
        self.preset_combo.setMaxVisibleItems(18)
        if self.preset_combo.view() is not None:
            self.preset_combo.view().setMinimumWidth(260)
        self.preset_combo.setToolTip(
            t("presets.combo_tooltip", "Apply a Smart or Creator preset, or manage custom profiles.")
        )
        self._rebuild_preset_combo()
        grid.addLayout(_field_block(self.preset_lbl_widget, self.preset_combo), 0, 0, 1, 2)

        # Row 1: Full-width 50/50 Mode segmented toggle (36px)
        self.mode_lbl_widget = QLabel(_strip_trailing_colon(t("home.mode_label", "Mode")))
        self.mode_lbl_widget.setObjectName("muted")
        self._mode_switch_frame = QFrame()
        self._mode_switch_frame.setObjectName("ModeSwitchFrame")
        self._mode_switch_frame.setFixedHeight(36)
        self._mode_switch_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        seg_row = QHBoxLayout(self._mode_switch_frame)
        seg_row.setContentsMargins(3, 3, 3, 3)
        seg_row.setSpacing(3)

        self.video_radio = QPushButton(t("home.video_radio", "Video"))
        self.video_radio.setObjectName("pillTab")
        self.video_radio.setCheckable(True)
        self.video_radio.setChecked(True)
        self.video_radio.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.video_radio.setCursor(Qt.CursorShape.PointingHandCursor)
        self.video_radio.setToolTip("Download video streams with selectable resolution.")

        self.audio_radio = QPushButton(t("home.audio_radio", "Audio"))
        self.audio_radio.setObjectName("pillTab")
        self.audio_radio.setCheckable(True)
        self.audio_radio.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.audio_radio.setCursor(Qt.CursorShape.PointingHandCursor)
        self.audio_radio.setToolTip("Extract audio tracks and convert to MP3, M4A, WAV, FLAC, OPUS, etc.")

        self.format_group = QButtonGroup(self)
        self.format_group.setExclusive(True)
        self.format_group.addButton(self.video_radio)
        self.format_group.addButton(self.audio_radio)
        seg_row.addWidget(self.video_radio, 1)
        seg_row.addWidget(self.audio_radio, 1)
        grid.addLayout(_field_block(self.mode_lbl_widget, self._mode_switch_frame), 1, 0, 1, 2)

        # Row 2: Equal 50/50 Quality & Save as split (36px)
        self.quality_lbl_widget = QLabel(_strip_trailing_colon(t("home.quality_lbl", "Quality")))
        self.quality_lbl_widget.setObjectName("muted")
        self.quality_combo = QComboBox()
        self.quality_combo.addItems(VIDEO_QUALITIES)
        self.quality_combo.setMinimumWidth(0)
        self.quality_combo.setFixedHeight(36)
        self.quality_combo.setStyleSheet("QComboBox { min-height: 22px; max-height: 22px; padding: 6px 26px 6px 10px; }")
        self.quality_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.quality_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        self.quality_combo.setMinimumContentsLength(12)
        if self.quality_combo.view() is not None:
            self.quality_combo.view().setMinimumWidth(220)
        self.quality_combo.setToolTip("Select desired video resolution (e.g. 2160p 4K, 1080p, 720p, 480p) or audio bitrate.")
        grid.addLayout(_field_block(self.quality_lbl_widget, self.quality_combo), 2, 0)

        self.save_as_lbl_widget = QLabel(_strip_trailing_colon(t("home.save_as_lbl", "Save as")))
        self.save_as_lbl_widget.setObjectName("muted")
        self.output_format_combo = QComboBox()
        self.output_format_combo.addItems(VIDEO_OUTPUT_FORMATS)
        self.output_format_combo.setMinimumWidth(0)
        self.output_format_combo.setFixedHeight(36)
        self.output_format_combo.setStyleSheet("QComboBox { min-height: 22px; max-height: 22px; padding: 6px 26px 6px 10px; }")
        self.output_format_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.output_format_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        self.output_format_combo.setMinimumContentsLength(8)
        if self.output_format_combo.view() is not None:
            self.output_format_combo.view().setMinimumWidth(160)
        self.output_format_combo.setToolTip("Select output container format (MP4, MKV, MP3, WAV, etc.).")
        grid.addLayout(_field_block(self.save_as_lbl_widget, self.output_format_combo), 2, 1)

        # Row 3: Full-width Save to QLineEdit on own row + Browse... / Open Folder 50/50 underneath
        self.save_to_lbl_widget = QLabel(_strip_trailing_colon(t("home.save_to_lbl", "Save to")))
        self.save_to_lbl_widget.setObjectName("muted")
        save_col = QVBoxLayout()
        save_col.setContentsMargins(0, 0, 0, 0)
        save_col.setSpacing(6)
        self.output_path = QLineEdit()
        self.output_path.setFixedHeight(36)
        self.output_path.setPlaceholderText("Save folder")
        self.output_path.setToolTip("Destination folder where downloaded media files will be saved.")
        save_col.addWidget(self.output_path)

        save_btn_row = QHBoxLayout()
        save_btn_row.setContentsMargins(0, 0, 0, 0)
        save_btn_row.setSpacing(8)
        self.browse_button = QPushButton(t("settings.browse", "Browse…"))
        self.browse_button.setFixedHeight(34)
        self.browse_button.setStyleSheet("QPushButton { min-height: 20px; max-height: 22px; padding: 5px 12px; }")
        self.browse_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.browse_button.setToolTip("Browse and select a destination folder on your computer.")
        self.open_folder_button = QPushButton(t("home.open_folder_btn", "Open Folder"))
        self.open_folder_button.setFixedHeight(34)
        self.open_folder_button.setIconSize(QSize(16, 16))
        self.open_folder_button.setStyleSheet("QPushButton { min-height: 20px; max-height: 22px; padding: 5px 12px; }")
        self.open_folder_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.open_folder_button.setToolTip(t("home.open_folder_tooltip", "Open Save Folder"))
        self.open_folder_button.setAccessibleName(t("home.open_folder_tooltip", "Open Save Folder"))
        save_btn_row.addWidget(self.browse_button, 1)
        save_btn_row.addWidget(self.open_folder_button, 1)
        save_col.addLayout(save_btn_row)
        grid.addLayout(_field_block(self.save_to_lbl_widget, save_col), 3, 0, 1, 2)

        # Row 4: Dedicated Single video only row
        single_row = QHBoxLayout()
        single_row.setContentsMargins(0, 2, 0, 0)
        single_row.setSpacing(10)
        single_text_col = QVBoxLayout()
        single_text_col.setContentsMargins(0, 0, 0, 0)
        single_text_col.setSpacing(1)
        self.single_only_title_lbl = QLabel(t("home.single_video_short", "Single video only"))
        self.single_only_desc_lbl = QLabel(
            t("home.single_video_desc", "Ignore playlist parameters in pasted URLs")
        )
        self.single_only_desc_lbl.setObjectName("muted")
        self.single_only_desc_lbl.setWordWrap(True)
        single_text_col.addWidget(self.single_only_title_lbl)
        single_text_col.addWidget(self.single_only_desc_lbl)

        self.single_only_check = AnimatedToggleSwitch("", self)
        self.single_only_check.setChecked(True)
        self.single_only_check.setAccessibleName(t("home.single_video_short", "Single video only"))
        self.single_only_check.setToolTip("Ignore playlist context and download only the specific video link.")
        single_row.addLayout(single_text_col, 1)
        single_row.addWidget(self.single_only_check, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        grid.addLayout(single_row, 4, 0, 1, 2)

        vbox.addLayout(grid)
        vbox.addSpacing(10)

        # Bottom Action Footer (anchored tightly beneath controls, eliminating mid-panel void)
        footer_vbox = QVBoxLayout()
        footer_vbox.setContentsMargins(0, 2, 0, 0)
        footer_vbox.setSpacing(8)

        self.download_button = QPushButton(t("home.download_btn", "Start Download Queue"))
        self.download_button.setObjectName("primary")
        self.download_button.setFixedHeight(36)
        self.download_button.setStyleSheet("QPushButton#primary { min-height: 22px; max-height: 22px; padding: 6px 14px; }")
        self.download_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.download_button.setToolTip("Start downloading all links currently in the queue.")
        footer_vbox.addWidget(self.download_button)

        sec_row = QHBoxLayout()
        sec_row.setContentsMargins(0, 0, 0, 0)
        sec_row.setSpacing(8)

        self.pause_resume_button = QPushButton(t("home.pause_btn", "Pause"))
        self.pause_resume_button.setObjectName("PauseResumeBtn")
        self.pause_resume_button.setFixedHeight(36)
        self.pause_resume_button.setStyleSheet("QPushButton { min-height: 22px; max-height: 22px; padding: 6px 12px; }")
        self.pause_resume_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.pause_resume_button.setEnabled(False)
        self.pause_resume_button.setToolTip(
            t("home.pause_resume_tooltip", "Pause or resume active downloads without discarding partial files.")
        )

        self.cancel_button = QPushButton(t("home.cancel_btn", "Cancel"))
        self.cancel_button.setFixedHeight(36)
        self.cancel_button.setStyleSheet("QPushButton { min-height: 22px; max-height: 22px; padding: 6px 12px; }")
        self.cancel_button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cancel_button.setEnabled(False)
        self.cancel_button.setToolTip("Cancel ongoing download operations.")

        self.advanced_toggle = QToolButton(self)
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.setFixedHeight(36)
        self.advanced_toggle.setStyleSheet("QToolButton { min-height: 22px; max-height: 22px; padding: 6px 12px; }")
        self.advanced_toggle.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.advanced_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.advanced_toggle.setIconSize(QSize(15, 15))
        self.advanced_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.advanced_toggle.setText(t("home.advanced_btn", "Advanced"))
        self.advanced_toggle.setToolTip(t("home.advanced_options", "Advanced download & conversion options"))
        self.advanced_toggle.toggled.connect(self._on_advanced_toggle_changed)
        self.advanced_toggle.hide()

        sec_row.addWidget(self.pause_resume_button, 1)
        sec_row.addWidget(self.cancel_button, 1)
        footer_vbox.addLayout(sec_row)
        vbox.addLayout(footer_vbox)
        vbox.addStretch(1)
        return card

    def _build_lower_dock(self) -> QFrame:
        dock = QFrame()
        dock.setObjectName("LowerDock")
        dock.setMinimumHeight(140)
        vbox = QVBoxLayout(dock)
        vbox.setContentsMargins(8, 8, 8, 8)
        vbox.setSpacing(6)

        # Recovery banner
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
        vbox.addWidget(self.recovery_banner)

        queue_container = QWidget()
        queue_grid = QGridLayout(queue_container)
        queue_grid.setContentsMargins(0, 0, 0, 0)
        queue_grid.setSpacing(0)

        class _CompactQueueTable(QTableWidget):
            def sizeHint(self) -> QSize:
                hint = super().sizeHint()
                return QSize(hint.width(), 44)

            def minimumSizeHint(self) -> QSize:
                hint = super().minimumSizeHint()
                return QSize(hint.width(), 40)

        self.queue_table = _CompactQueueTable()
        self.queue_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.queue_table.setColumnCount(6)
        self.queue_table.setHorizontalHeaderLabels([
            "#",
            t("home.queue_col_title", "Title / URL"),
            t("home.queue_col_status", "Status"),
            t("home.queue_col_progress", "Progress"),
            t("home.queue_col_speed", "Speed"),
            t("home.queue_col_eta", "ETA"),
        ])
        header = self.queue_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(0, 36)
        self.queue_table.setColumnWidth(2, 160)
        self.queue_table.setColumnWidth(3, 140)
        self.queue_table.setColumnWidth(4, 95)
        self.queue_table.setColumnWidth(5, 75)
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.verticalHeader().setDefaultSectionSize(QueueItemDelegate.ROW_HEIGHT)
        self.queue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.queue_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.queue_table.setShowGrid(False)
        self.queue_table.setAlternatingRowColors(False)
        self.queue_table.setMouseTracking(True)
        self.queue_table.setItemDelegate(QueueItemDelegate(self.queue_table))
        self.queue_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self._show_queue_context_menu)
        queue_grid.addWidget(self.queue_table, 0, 0)

        self.queue_empty_overlay = QWidget(queue_container)
        self.queue_empty_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.queue_empty_overlay.setStyleSheet("background: transparent;")
        empty_vbox = QVBoxLayout(self.queue_empty_overlay)
        empty_vbox.setContentsMargins(16, 8, 16, 8)
        empty_vbox.setSpacing(4)
        empty_vbox.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_empty_title_lbl = QLabel(t("home.queue_empty_title", "Queue is empty"))
        self.queue_empty_title_lbl.setObjectName("sectionTitle")
        self.queue_empty_title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_empty_hint_lbl = QLabel(
            t("home.queue_empty_hint", "Paste one or more links above and click Start Download Queue")
        )
        self.queue_empty_hint_lbl.setObjectName("muted")
        self.queue_empty_hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_empty_hint_lbl.setWordWrap(True)
        empty_vbox.addWidget(self.queue_empty_title_lbl)
        empty_vbox.addWidget(self.queue_empty_hint_lbl)
        queue_grid.addWidget(self.queue_empty_overlay, 0, 0, Qt.AlignmentFlag.AlignCenter)

        self.queue_log_panel = QueueAndLogPanel(
            dock,
            queue_widget=queue_container,
            queue_label=t("home.queue_title", "Download Queue"),
            log_label=t("home.log_title", "Log Stream"),
            log_object_name="logBox",
            on_copy_log=lambda _txt: self._copy_log_text(),
        )

        # Downloader Queue toolbar: After queue combo + Recovery Report + Retry Failed + Clear Queue
        self.post_queue_lbl = QLabel(_strip_trailing_colon(t("queue.after_queue_lbl", "After queue")))
        self.post_queue_lbl.setObjectName("muted")
        self.post_queue_lbl.hide()
        self.post_queue_action_combo = QComboBox(self.queue_log_panel.queue_toolbar_page)
        self.post_queue_action_combo.setObjectName("AfterQueueCombo")
        self.post_queue_action_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.post_queue_action_combo.setMinimumContentsLength(10)
        self.post_queue_action_combo.setMinimumWidth(98)
        self.post_queue_action_combo.setMaximumWidth(106)
        self.post_queue_action_combo.setFixedHeight(28)
        self.post_queue_action_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.post_queue_action_combo.setStyleSheet(
            "QComboBox#AfterQueueCombo { min-height: 18px; max-height: 20px; padding: 2px 13px 2px 5px; font-size: 8pt; }"
            "QComboBox#AfterQueueCombo::drop-down { width: 13px; border: none; background: transparent; }"
            "QComboBox#AfterQueueCombo::down-arrow { width: 9px; height: 9px; margin: 0px; }"
        )
        self.post_queue_action_combo.addItem(t("queue.after_none", "Do nothing"), "none")
        self.post_queue_action_combo.addItem(t("queue.after_open_folder", "Open folder"), "open_folder")
        self.post_queue_action_combo.addItem(t("queue.after_sleep", "Sleep PC"), "sleep")
        self.post_queue_action_combo.addItem(t("queue.after_hibernate", "Hibernate PC"), "hibernate")
        self.post_queue_action_combo.addItem(t("queue.after_shutdown", "Shut down PC"), "shutdown")
        if self.post_queue_action_combo.view() is not None:
            self.post_queue_action_combo.view().setMinimumWidth(148)
        self.post_queue_action_combo.setToolTip(
            t("queue.after_queue_tooltip", "Action to run automatically after all queued downloads finish.")
        )

        btn_compact_qss = "QPushButton { min-height: 18px; max-height: 20px; padding: 2px 4px; font-size: 8pt; min-width: 0px; }"
        self.queue_recovery_btn = QPushButton(t("home.queue_recovery_btn", "Recovery Report"))
        self.queue_recovery_btn.setFixedHeight(28)
        self.queue_recovery_btn.setIconSize(QSize(11, 11))
        self.queue_recovery_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.queue_recovery_btn.setStyleSheet(btn_compact_qss)
        self.queue_recovery_btn.setEnabled(False)
        self.queue_recovery_btn.setToolTip("View structured error codes, reasons, and recommended actions for failed downloads.")
        self.queue_recovery_btn.clicked.connect(self._show_batch_recovery_dialog)

        self.queue_retry_btn = QPushButton(t("home.queue_retry_btn", "Retry Failed"))
        self.queue_retry_btn.setObjectName("QueueRetryBtn")
        self.queue_retry_btn.setProperty("hasFailed", "false")
        self.queue_retry_btn.setFixedHeight(28)
        self.queue_retry_btn.setIconSize(QSize(11, 11))
        self.queue_retry_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.queue_retry_btn.setStyleSheet(btn_compact_qss)
        self.queue_retry_btn.setEnabled(False)
        self.queue_retry_btn.setToolTip("Re-queue every failed item from the last run.")
        self.queue_retry_btn.clicked.connect(self._retry_failed_from_queue)

        self.queue_clear_btn = QPushButton(t("home.queue_clear_btn", "Clear Queue"))
        self.queue_clear_btn.setFixedHeight(28)
        self.queue_clear_btn.setIconSize(QSize(11, 11))
        self.queue_clear_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.queue_clear_btn.setStyleSheet(btn_compact_qss)
        self.queue_clear_btn.setEnabled(False)
        self.queue_clear_btn.clicked.connect(self._clear_queue_view)

        self.queue_log_panel.queue_toolbar_layout.setSpacing(2)
        self.queue_log_panel.add_queue_toolbar_widget(self.post_queue_action_combo)
        self.queue_log_panel.add_queue_toolbar_widget(self.queue_recovery_btn)
        self.queue_log_panel.add_queue_toolbar_widget(self.queue_retry_btn)
        self.queue_log_panel.add_queue_toolbar_widget(self.queue_clear_btn)

        # Compatibility aliases for existing references & tests
        self._dock_tab_bar = self.queue_log_panel.tab_bar_frame
        self.dock_tab_queue = self.queue_log_panel.queue_tab_btn
        self.dock_tab_logs = self.queue_log_panel.log_tab_btn
        self.dock_actions_stack = self.queue_log_panel.toolbar_stack
        self.dock_actions_queue = self.queue_log_panel.queue_toolbar_page
        self.dock_actions_logs = self.queue_log_panel.log_toolbar_page
        self.dock_stack = self.queue_log_panel.content_stack
        self.log_box = self.queue_log_panel.log_box
        self.log_buffer = self.queue_log_panel.log_buffer
        self._log_filter_frame = self.queue_log_panel.log_filter_frame
        self._log_filter_group = self.queue_log_panel.log_filter_group
        self.log_filter_all_btn = self.queue_log_panel.log_filter_all_btn
        self.log_filter_simple_btn = self.queue_log_panel.log_filter_simple_btn
        self.log_filter_details_btn = self.queue_log_panel.log_filter_details_btn
        self.log_filter_errors_btn = self.queue_log_panel.log_filter_errors_btn
        self.copy_log_btn = self.queue_log_panel.copy_log_btn
        self.clear_log_btn = self.queue_log_panel.clear_log_btn
        self._active_log_filter = self.queue_log_panel.active_log_filter()
        self.queue_log_panel.log_filter_changed.connect(
            lambda mode: setattr(self, "_active_log_filter", mode)
        )

        vbox.addWidget(self.queue_log_panel, 1)
        self._set_dock_tab(0)
        return dock

    def _build_advanced_drawer_pages(self) -> tuple[QWidget, QWidget, QWidget]:
        def _configure_drawer_input(widget: QWidget) -> None:
            widget.setMinimumWidth(0)
            widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            if isinstance(widget, QComboBox):
                widget.setSizeAdjustPolicy(
                    QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
                )

        # Page 0: Auth & Media
        auth_page = QWidget()
        auth_page.setStyleSheet("background: transparent;")
        auth_vbox = QVBoxLayout(auth_page)
        auth_vbox.setContentsMargins(0, 0, 0, 0)
        auth_vbox.setSpacing(14)

        self.auth_box = QGroupBox(_escape_qt_amp(t("drawer.auth_net_section", "Authentication & Network")))
        auth_grid = QGridLayout(self.auth_box)
        auth_grid.setContentsMargins(16, 18, 16, 16)
        auth_grid.setHorizontalSpacing(10)
        auth_grid.setVerticalSpacing(12)

        self.browser_cookies_lbl = QLabel(t("advanced.cookie_browser", "Browser cookies:"))
        self.cookie_browser_combo = QComboBox()
        self.cookie_browser_combo.addItems(["None", "chrome", "edge", "firefox", "brave", "vivaldi", "opera", "safari", "Custom cookies.txt file..."])
        self.cookie_browser_combo.setToolTip("Import browser cookies to bypass login screens or age restrictions.")
        _configure_drawer_input(self.cookie_browser_combo)

        self.cookies_file_lbl = QLabel(t("advanced.cookies_file", "Cookies file:"))
        cookie_row = QHBoxLayout()
        cookie_row.setSpacing(10)
        self.cookie_file_input = QLineEdit()
        self.cookie_file_input.setPlaceholderText("Path to cookies.txt")
        self.cookie_file_input.setToolTip("Validated Netscape-format cookies.txt file used only with your confirmation.")
        _configure_drawer_input(self.cookie_file_input)
        self.cookie_browse_btn = QPushButton(t("advanced.browse_cookie", "Import and validate"))
        self.cookie_browse_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.cookie_browse_btn.setToolTip("Browse and select a cookies.txt file.")
        self.cookie_browse_btn.clicked.connect(self._choose_cookie_file)
        cookie_row.addWidget(self.cookie_file_input, 1)
        cookie_row.addWidget(self.cookie_browse_btn)

        self.remember_cookie_path_check = QCheckBox(t("advanced.remember_cookie", "Remember path"))
        self.remember_cookie_path_check.setToolTip("Save only the file path, never cookie contents. You will still confirm before use.")

        self.proxy_optional_lbl = QLabel(t("advanced.proxy_lbl", "Proxy (optional):"))
        self.proxy_input = QLineEdit()
        self.proxy_input.setPlaceholderText("http://user:pass@host:port")
        self.proxy_input.setToolTip("Route downloads through HTTP/HTTPS/SOCKS proxy server.")
        _configure_drawer_input(self.proxy_input)

        self.max_concurrent_lbl = QLabel(t("advanced.max_concurrent", "Concurrent downloads (1–8):"))
        self.max_concurrent_spin = QSpinBox()
        self.max_concurrent_spin.setObjectName("MaxConcurrentSpin")
        self.max_concurrent_spin.setRange(1, 8)
        self.max_concurrent_spin.setValue(3)
        self.max_concurrent_spin.setMinimumWidth(0)
        self.max_concurrent_spin.setMaximumWidth(90)
        self.max_concurrent_spin.setToolTip(
            t("advanced.max_concurrent_tooltip", "Maximum simultaneous downloads (1–8). Per-host cap remains 2.")
        )

        self.speed_limit_lbl = QLabel(t("advanced.speed_limit", "Speed limit:"))
        speed_row = QHBoxLayout()
        speed_row.setSpacing(8)
        self.speed_limit_combo = QComboBox()
        self.speed_limit_combo.setObjectName("SpeedLimitCombo")
        self.speed_limit_combo.addItem(t("advanced.speed_unlimited", "Unlimited"), 0)
        self.speed_limit_combo.addItem(t("advanced.speed_1m", "1 MB/s"), 1024)
        self.speed_limit_combo.addItem(t("advanced.speed_2m", "2 MB/s"), 2048)
        self.speed_limit_combo.addItem(t("advanced.speed_5m", "5 MB/s"), 5120)
        self.speed_limit_combo.addItem(t("advanced.speed_10m", "10 MB/s"), 10240)
        self.speed_limit_combo.addItem(t("advanced.speed_custom", "Custom KB/s"), "custom")
        self.speed_limit_combo.setToolTip(
            t("advanced.speed_limit_tooltip", "Limit combined download bandwidth across active workers.")
        )
        _configure_drawer_input(self.speed_limit_combo)

        self.speed_limit_custom_spin = QSpinBox()
        self.speed_limit_custom_spin.setObjectName("SpeedLimitCustomSpin")
        self.speed_limit_custom_spin.setRange(1, 1000000)
        self.speed_limit_custom_spin.setValue(512)
        self.speed_limit_custom_spin.setSuffix(" KB/s")
        self.speed_limit_custom_spin.setMinimumWidth(0)
        self.speed_limit_custom_spin.setMaximumWidth(130)
        self.speed_limit_custom_spin.setToolTip(
            t("advanced.speed_custom_tooltip", "Custom combined bandwidth limit in KB/s.")
        )
        self.speed_limit_custom_spin.setVisible(False)
        speed_row.addWidget(self.speed_limit_combo, 1)
        speed_row.addWidget(self.speed_limit_custom_spin, 0)

        self.batch_pacing_lbl = QLabel(t("advanced.batch_pacing", "Batch pacing:"))
        self.batch_pacing_combo = QComboBox()
        self.batch_pacing_combo.setObjectName("BatchPacingCombo")
        self.batch_pacing_combo.addItem(t("advanced.batch_pacing_auto", "Auto (Recommended)"), "auto")
        self.batch_pacing_combo.addItem(t("advanced.batch_pacing_gentle", "Gentle (Extra anti-429)"), "gentle")
        self.batch_pacing_combo.addItem(t("advanced.batch_pacing_off", "Off"), "off")
        self.batch_pacing_combo.setToolTip(
            t(
                "advanced.batch_pacing_tooltip",
                "Automatically space out large per-domain batches and cool down on HTTP 429 rate limits.",
            )
        )
        _configure_drawer_input(self.batch_pacing_combo)

        auth_grid.addWidget(self.browser_cookies_lbl, 0, 0)
        auth_grid.addWidget(self.cookie_browser_combo, 0, 1)
        auth_grid.addWidget(self.cookies_file_lbl, 1, 0)
        auth_grid.addLayout(cookie_row, 1, 1)
        auth_grid.addWidget(self.remember_cookie_path_check, 2, 1)
        auth_grid.addWidget(self.proxy_optional_lbl, 3, 0)
        auth_grid.addWidget(self.proxy_input, 3, 1)
        auth_grid.addWidget(self.max_concurrent_lbl, 4, 0)
        auth_grid.addWidget(self.max_concurrent_spin, 4, 1)
        auth_grid.addWidget(self.speed_limit_lbl, 5, 0)
        auth_grid.addLayout(speed_row, 5, 1)
        auth_grid.addWidget(self.batch_pacing_lbl, 6, 0)
        auth_grid.addWidget(self.batch_pacing_combo, 6, 1)
        auth_grid.setColumnStretch(1, 1)
        auth_vbox.addWidget(self.auth_box)

        self.subtitles_box = QGroupBox(_escape_qt_amp(t("drawer.subtitles_section", "Subtitles & Captions")))
        sub_grid = QGridLayout(self.subtitles_box)
        sub_grid.setContentsMargins(16, 18, 16, 16)
        sub_grid.setHorizontalSpacing(10)
        sub_grid.setVerticalSpacing(12)

        self.download_subs_check = QCheckBox(t("advanced.subtitles", "Download subtitles"))
        self.download_subs_check.setToolTip("Download closed caption / subtitle files.")
        self.auto_subs_check = QCheckBox(t("advanced.auto_subs", "Include auto-generated"))
        self.auto_subs_check.setToolTip("Include automatically generated subtitle tracks.")
        self.sub_languages_lbl = QLabel(t("advanced.sub_langs", "Languages:"))
        sub_lang_row = QHBoxLayout()
        sub_lang_row.setSpacing(10)
        self.sub_lang_input = QLineEdit("en.*")
        self.sub_lang_input.setToolTip("Comma-separated language codes or regex patterns (e.g. en.*, es, fr).")
        _configure_drawer_input(self.sub_lang_input)
        self.sub_lang_pick_btn = QPushButton(t("advanced.sub_langs_btn", "Select Languages..."))
        self.sub_lang_pick_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.sub_lang_pick_btn.setToolTip("Open searchable multi-select dialog for choosing subtitle language codes.")
        self.sub_lang_pick_btn.clicked.connect(self._choose_subtitle_languages)
        sub_lang_row.addWidget(self.sub_lang_input, 1)
        sub_lang_row.addWidget(self.sub_lang_pick_btn)

        sub_grid.addWidget(self.download_subs_check, 0, 0)
        sub_grid.addWidget(self.auto_subs_check, 0, 1)
        sub_grid.addWidget(self.sub_languages_lbl, 1, 0)
        sub_grid.addLayout(sub_lang_row, 1, 1)
        sub_grid.setColumnStretch(1, 1)
        auth_vbox.addWidget(self.subtitles_box)

        self.meta_box = QGroupBox(_escape_qt_amp(t("drawer.meta_format_section", "Metadata & Format")))
        meta_vbox = QVBoxLayout(self.meta_box)
        meta_vbox.setContentsMargins(16, 18, 16, 16)
        meta_vbox.setSpacing(12)

        meta_checks = QGridLayout()
        meta_checks.setContentsMargins(0, 0, 0, 0)
        meta_checks.setHorizontalSpacing(16)
        meta_checks.setVerticalSpacing(8)
        self.embed_metadata_check = QCheckBox(t("advanced.embed_metadata", "Embed metadata"))
        self.embed_metadata_check.setChecked(True)
        self.embed_metadata_check.setToolTip("Embed media title, artist, uploader, and release tags directly into output files.")
        self.embed_thumb_check = QCheckBox(t("advanced.embed_thumbnail", "Embed thumbnail"))
        self.embed_thumb_check.setToolTip("Embed video thumbnail image into output audio/video file cover art.")
        self.live_start_check = QCheckBox(t("advanced.live_start", "Live: start from beginning"))
        self.live_start_check.setToolTip("For ongoing live streams, start downloading from the beginning.")
        meta_checks.addWidget(self.embed_metadata_check, 0, 0)
        meta_checks.addWidget(self.embed_thumb_check, 0, 1)
        meta_checks.addWidget(self.live_start_check, 1, 0, 1, 2)
        meta_checks.setColumnStretch(0, 1)
        meta_checks.setColumnStretch(1, 1)
        meta_vbox.addLayout(meta_checks)

        fmt_id_row = QHBoxLayout()
        fmt_id_row.setSpacing(10)
        self.exact_format_lbl = QLabel(t("advanced.custom_format", "Exact format ID(s) (optional):"))
        self.format_id_input = QLineEdit()
        self.format_id_input.setFixedHeight(36)
        self.format_id_input.setToolTip("Specify custom yt-dlp format codes (e.g. 137+140).")
        _configure_drawer_input(self.format_id_input)
        self.list_formats_btn = QPushButton(t("advanced.list_formats", "List formats"))
        self.list_formats_btn.setFixedHeight(36)
        self.list_formats_btn.setStyleSheet("QPushButton { min-height: 22px; max-height: 22px; padding: 6px 12px; }")
        self.list_formats_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.list_formats_btn.setToolTip("Fetch and display all available format IDs for the entered video URL.")
        self.list_formats_btn.clicked.connect(self._list_formats)
        fmt_id_row.addWidget(self.exact_format_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        fmt_id_row.addWidget(self.format_id_input, 1, Qt.AlignmentFlag.AlignVCenter)
        fmt_id_row.addWidget(self.list_formats_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        meta_vbox.addLayout(fmt_id_row)

        dup_row = QHBoxLayout()
        dup_row.setSpacing(10)
        self.duplicate_policy_lbl = QLabel(t("advanced.duplicate_policy", "Duplicate handling:"))
        self.duplicate_policy_combo = QComboBox()
        self.duplicate_policy_combo.addItem(t("advanced.duplicate_skip", "Skip existing"), "skip")
        self.duplicate_policy_combo.addItem(t("advanced.duplicate_better_only", "Better quality only"), "better_only")
        self.duplicate_policy_combo.addItem(t("advanced.duplicate_rename", "Auto-rename"), "rename")
        self.duplicate_policy_combo.addItem(t("advanced.duplicate_overwrite", "Overwrite"), "overwrite")
        self.duplicate_policy_combo.setToolTip(
            "Choose how previously downloaded media in your archive is handled."
        )
        _configure_drawer_input(self.duplicate_policy_combo)
        dup_row.addWidget(self.duplicate_policy_lbl)
        dup_row.addWidget(self.duplicate_policy_combo, 1)
        meta_vbox.addLayout(dup_row)

        shorts_row = QHBoxLayout()
        shorts_row.setSpacing(10)
        self.shorts_filter_lbl = QLabel(t("advanced.shorts_filter", "Shorts filter:"))
        self.shorts_filter_combo = QComboBox()
        self.shorts_filter_combo.addItem(t("advanced.shorts_all", "Include all"), "all")
        self.shorts_filter_combo.addItem(t("advanced.shorts_exclude", "Exclude Shorts"), "exclude_shorts")
        self.shorts_filter_combo.addItem(t("advanced.shorts_only", "Shorts only"), "only_shorts")
        self.shorts_filter_combo.setToolTip(
            t(
                "advanced.shorts_filter_tooltip",
                "Filter out or isolate YouTube Shorts, TikToks, and Reels when expanding playlists.",
            )
        )
        _configure_drawer_input(self.shorts_filter_combo)
        shorts_row.addWidget(self.shorts_filter_lbl)
        shorts_row.addWidget(self.shorts_filter_combo, 1)
        meta_vbox.addLayout(shorts_row)
        auth_vbox.addWidget(self.meta_box)

        # SponsorBlock sub-group (Auth & Media)
        self.sponsorblock_box = QGroupBox(_escape_qt_amp(t("advanced.sponsorblock_group", "SponsorBlock")))
        sb_vbox = QVBoxLayout(self.sponsorblock_box)
        sb_vbox.setContentsMargins(16, 18, 16, 16)
        sb_vbox.setSpacing(10)

        sb_mode_row = QHBoxLayout()
        sb_mode_row.setSpacing(10)
        self.sponsorblock_mode_lbl = QLabel(t("advanced.sponsorblock_mode", "Mode:"))
        self.sponsorblock_mode_combo = QComboBox()
        self.sponsorblock_mode_combo.addItem(t("advanced.sb_mode_off", "Off"), "off")
        self.sponsorblock_mode_combo.addItem(t("advanced.sb_mode_mark", "Mark as Chapters"), "mark")
        self.sponsorblock_mode_combo.addItem(t("advanced.sb_mode_remove", "Remove / Cut Segments"), "remove")
        self.sponsorblock_mode_combo.setToolTip(
            "Mark SponsorBlock segments as chapters or cut them out during download."
        )
        _configure_drawer_input(self.sponsorblock_mode_combo)
        sb_mode_row.addWidget(self.sponsorblock_mode_lbl)
        sb_mode_row.addWidget(self.sponsorblock_mode_combo, 1)
        sb_vbox.addLayout(sb_mode_row)

        sb_cat_grid = QGridLayout()
        sb_cat_grid.setContentsMargins(0, 0, 0, 0)
        sb_cat_grid.setHorizontalSpacing(10)
        sb_cat_grid.setVerticalSpacing(6)
        self.sponsorblock_category_checks: dict[str, QCheckBox] = {}
        for idx, (cat_key, i18n_key, default_lbl) in enumerate(_SPONSORBLOCK_CATEGORY_SPECS):
            cb = QCheckBox(t(i18n_key, default_lbl))
            cb.setMinimumWidth(0)
            cb.setChecked(cat_key in DEFAULT_SPONSORBLOCK_CATEGORIES)
            sb_cat_grid.addWidget(cb, idx // 4, idx % 4)
            self.sponsorblock_category_checks[cat_key] = cb
        for col in range(4):
            sb_cat_grid.setColumnStretch(col, 1)
        sb_vbox.addLayout(sb_cat_grid)
        self._sync_sponsorblock_categories_enabled()
        auth_vbox.addWidget(self.sponsorblock_box)

        # Page 1: Conversion & Trim
        convert_page = QWidget()
        convert_page.setStyleSheet("background: transparent;")
        convert_vbox = QVBoxLayout(convert_page)
        convert_vbox.setContentsMargins(0, 0, 0, 0)
        convert_vbox.setSpacing(14)

        self.conv_box = QGroupBox(_escape_qt_amp(t("advanced.conversion_group", "Local conversion settings")))
        conv_outer = QVBoxLayout(self.conv_box)
        conv_outer.setContentsMargins(16, 18, 16, 16)
        conv_outer.setSpacing(12)

        reencode_row = QHBoxLayout()
        reencode_row.setContentsMargins(0, 0, 0, 0)
        reencode_row.setSpacing(12)
        reencode_text_col = QVBoxLayout()
        reencode_text_col.setContentsMargins(0, 0, 0, 0)
        reencode_text_col.setSpacing(2)
        self.force_reencode_title_lbl = QLabel(t("drawer.force_reencode_title", "Force Re-Encode"))
        self.force_reencode_title_lbl.setStyleSheet("font-weight: 600;")
        self.force_reencode_desc_lbl = QLabel(
            t("drawer.force_reencode_desc", "Transcode media with the codec & bitrate rules below")
        )
        self.force_reencode_desc_lbl.setObjectName("muted")
        self.force_reencode_desc_lbl.setWordWrap(True)
        reencode_text_col.addWidget(self.force_reencode_title_lbl)
        reencode_text_col.addWidget(self.force_reencode_desc_lbl)

        self.force_reencode_check = AnimatedToggleSwitch("", self)
        self.force_reencode_check.setChecked(False)
        self.force_reencode_check.setAccessibleName(t("drawer.force_reencode_title", "Force Re-Encode"))
        self.force_reencode_check.setToolTip(
            t("drawer.force_reencode_desc", "Transcode media with the codec & bitrate rules below")
        )
        reencode_row.addLayout(reencode_text_col, 1)
        reencode_row.addWidget(self.force_reencode_check, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        conv_outer.addLayout(reencode_row)

        conv_grid = QGridLayout()
        conv_grid.setContentsMargins(0, 0, 0, 0)
        conv_grid.setHorizontalSpacing(10)
        conv_grid.setVerticalSpacing(12)

        self.video_codec_lbl = QLabel(t("advanced.video_codec", "Video codec:"))
        self.video_codec_combo = QComboBox()
        self.video_codec_combo.addItems(VIDEO_CODEC_OPTIONS)
        self.video_codec_combo.setToolTip("Select video re-encoding codec (H.264, HEVC, VP9, AV1, ProRes, MPEG-4).")
        _configure_drawer_input(self.video_codec_combo)

        self.video_bitrate_lbl = QLabel(t("advanced.video_bitrate", "Video bitrate:"))
        self.video_bitrate_input = QLineEdit()
        self.video_bitrate_input.setPlaceholderText("Auto (e.g. 8000k)")
        self.video_bitrate_input.setToolTip("Specify custom video bitrate (e.g. 8000k, 12M). Leave blank for auto.")
        _configure_drawer_input(self.video_bitrate_input)

        self.resolution_lbl = QLabel(t("advanced.resolution", "Resolution:"))
        self.resolution_combo = QComboBox()
        self.resolution_combo.addItems(VIDEO_RESOLUTION_OPTIONS)
        self.resolution_combo.setToolTip("Override video resolution scaling.")
        _configure_drawer_input(self.resolution_combo)

        self.fps_lbl = QLabel(t("advanced.fps", "FPS:"))
        self.frame_rate_combo = QComboBox()
        self.frame_rate_combo.addItems(FRAME_RATE_OPTIONS)
        self.frame_rate_combo.setToolTip("Override video frame rate (FPS) during local re-encoding.")
        _configure_drawer_input(self.frame_rate_combo)

        self.sample_rate_lbl = QLabel(t("advanced.sample_rate", "Sample rate:"))
        self.sample_rate_combo = QComboBox()
        self.sample_rate_combo.addItems(SAMPLE_RATE_OPTIONS)
        self.sample_rate_combo.setToolTip("Override audio sampling frequency (e.g. 44100 Hz, 48000 Hz).")
        _configure_drawer_input(self.sample_rate_combo)

        self.channels_lbl = QLabel(t("advanced.channels", "Channels:"))
        self.channel_combo = QComboBox()
        self.channel_combo.addItems(CHANNEL_OPTIONS)
        self.channel_combo.setToolTip("Override audio channel layout (Source, Mono, Stereo).")
        _configure_drawer_input(self.channel_combo)

        self.compression_lbl = QLabel(t("advanced.compression", "Compression:"))
        self.compression_combo = QComboBox()
        self.compression_combo.addItems(COMPRESSION_OPTIONS)
        self.compression_combo.setToolTip("Set compression level for FLAC or OPUS audio encoders.")
        _configure_drawer_input(self.compression_combo)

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

        conv_grid.addWidget(self.compression_lbl, 3, 0)
        conv_grid.addWidget(self.compression_combo, 3, 1)
        conv_grid.setColumnStretch(1, 1)
        conv_grid.setColumnStretch(3, 1)
        conv_outer.addLayout(conv_grid)

        plan_row = QHBoxLayout()
        plan_row.setContentsMargins(0, 2, 0, 0)
        plan_row.setSpacing(8)
        plan_row.addStretch(1)
        self.open_plan_cli_btn = QPushButton(
            _escape_qt_amp(t("menu.download_plan", "Download Plan & Raw CLI..."))
        )
        self.open_plan_cli_btn.setFixedHeight(34)
        self.open_plan_cli_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.open_plan_cli_btn.setToolTip(
            t("plan.pill_tooltip_hint", "Click to inspect Download Plan & yt-dlp CLI command")
        )
        self.open_plan_cli_btn.clicked.connect(self._show_download_plan_dialog)
        plan_row.addWidget(self.open_plan_cli_btn)
        conv_outer.addLayout(plan_row)
        convert_vbox.addWidget(self.conv_box)

        self.trim_box = QGroupBox(_escape_qt_amp(t("drawer.trim_naming_section", "Trim & File Naming")))
        trim_grid = QGridLayout(self.trim_box)
        trim_grid.setContentsMargins(16, 18, 16, 16)
        trim_grid.setHorizontalSpacing(10)
        trim_grid.setVerticalSpacing(12)

        self.clip_start_lbl = QLabel(t("drawer.start_time", "Start Time"))
        self.start_time_input = QLineEdit()
        self.start_time_input.setPlaceholderText("00:00:00 or 90s")
        self.start_time_input.setToolTip("Clip start timestamp (e.g. 00:01:30 or 90s).")
        _configure_drawer_input(self.start_time_input)

        self.clip_end_lbl = QLabel(t("drawer.end_time", "End Time"))
        self.end_time_input = QLineEdit()
        self.end_time_input.setPlaceholderText("00:05:00 or 300s")
        self.end_time_input.setToolTip("Clip end timestamp (e.g. 00:03:45 or 225s).")
        _configure_drawer_input(self.end_time_input)

        self.pattern_lbl = QLabel(t("advanced.pattern_lbl", "Filename pattern (optional):"))
        self.pattern_input = QLineEdit()
        self.pattern_input.setPlaceholderText("%(title)s [%(height)sp]")
        self.pattern_input.setToolTip("Customize output filename template pattern (e.g. %(title)s [%(height)sp]).")
        _configure_drawer_input(self.pattern_input)

        self.pattern_preset_combo = QComboBox()
        self.pattern_preset_combo.addItems([
            t("drawer.preset_templates", "Quick Templates"),
            "Standard: %(title)s [%(height)sp]",
            "By Uploader / Channel: %(uploader)s/%(title)s",
            "By Upload Date: %(upload_date)s/%(title)s",
            "By Resolution Subfolder: %(height)sp/%(title)s",
            "By Playlist Name: %(playlist_title)s/%(playlist_index)s - %(title)s",
            "Title & Video ID: %(title)s (%(id)s)",
        ])
        self.pattern_preset_combo.setToolTip("Pick dynamic folder structure or filename template presets.")
        self.pattern_preset_combo.currentIndexChanged.connect(self._on_pattern_preset_changed)
        _configure_drawer_input(self.pattern_preset_combo)

        self.embed_chapters_check = QCheckBox(t("advanced.embed_chapters", "Embed chapters"))
        self.embed_chapters_check.setChecked(True)
        self.embed_chapters_check.setMinimumWidth(0)
        self.embed_chapters_check.setToolTip("Embed chapter markers into the downloaded media container.")

        self.split_chapters_check = QCheckBox(
            t("advanced.split_chapters", "Split into separate files by chapter")
        )
        self.split_chapters_check.setChecked(False)
        self.split_chapters_check.setMinimumWidth(0)
        self.split_chapters_check.setToolTip("Split downloaded media into separate files for each chapter.")

        self.clean_sidecars_check = QCheckBox(t("advanced.clean_sidecars", "Clean temporary sidecar files after conversion"))
        self.clean_sidecars_check.setChecked(True)
        self.clean_sidecars_check.setToolTip("Automatically remove intermediate conversion files and sidecars after processing.")

        trim_grid.addWidget(self.clip_start_lbl, 0, 0)
        trim_grid.addWidget(self.start_time_input, 0, 1)
        trim_grid.addWidget(self.clip_end_lbl, 0, 2)
        trim_grid.addWidget(self.end_time_input, 0, 3)
        trim_grid.addWidget(self.pattern_lbl, 1, 0)
        trim_grid.addWidget(self.pattern_input, 1, 1, 1, 3)
        trim_grid.addWidget(self.pattern_preset_combo, 2, 1, 1, 3)
        trim_grid.addWidget(self.embed_chapters_check, 3, 0, 1, 4)
        trim_grid.addWidget(self.split_chapters_check, 4, 0, 1, 4)
        trim_grid.addWidget(self.clean_sidecars_check, 5, 0, 1, 4)
        trim_grid.setColumnStretch(1, 1)
        trim_grid.setColumnStretch(3, 1)
        convert_vbox.addWidget(self.trim_box)

        # Page 2: FFmpeg & Libraries
        ffmpeg_page = QWidget()
        ffmpeg_page.setStyleSheet("background: transparent;")
        ffmpeg_vbox = QVBoxLayout(ffmpeg_page)
        ffmpeg_vbox.setContentsMargins(0, 0, 0, 0)
        ffmpeg_vbox.setSpacing(14)

        self.ffmpeg_box = QGroupBox(_escape_qt_amp(t("advanced.ffmpeg_group", "FFmpeg & FFprobe location")))
        ffmpeg_layout = QVBoxLayout(self.ffmpeg_box)
        ffmpeg_layout.setContentsMargins(16, 18, 16, 16)
        ffmpeg_layout.setSpacing(12)
        ffmpeg_row = QHBoxLayout()
        ffmpeg_row.setSpacing(10)
        detected_ffmpeg = get_default_ffmpeg_path()
        self.ffmpeg_path_input = QLineEdit(detected_ffmpeg)
        self.ffmpeg_path_input.setPlaceholderText("Path to ffmpeg.exe")
        self.ffmpeg_path_input.setToolTip("Path to ffmpeg.exe binary for audio extraction, merging, and local re-encoding.")
        _configure_drawer_input(self.ffmpeg_path_input)
        self.ffmpeg_browse_btn = QPushButton(t("settings.browse", "Browse…"))
        self.ffmpeg_browse_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.ffmpeg_browse_btn.setToolTip("Browse for ffmpeg.exe on your system.")
        self.ffmpeg_browse_btn.clicked.connect(self._choose_ffmpeg_file)
        ffmpeg_row.addWidget(self.ffmpeg_path_input, 1)
        ffmpeg_row.addWidget(self.ffmpeg_browse_btn)
        ffmpeg_layout.addLayout(ffmpeg_row)

        ffmpeg_status_row = QHBoxLayout()
        ffmpeg_status_row.setContentsMargins(0, 0, 0, 0)
        ffmpeg_status_row.setSpacing(8)
        self._ffmpeg_status_dot = QLabel()
        self._ffmpeg_status_dot.setFixedSize(8, 8)
        self.ffmpeg_status_label = QLabel()
        self.ffmpeg_status_label.setWordWrap(True)
        ffmpeg_status_row.addWidget(self._ffmpeg_status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        ffmpeg_status_row.addWidget(self.ffmpeg_status_label, 1, Qt.AlignmentFlag.AlignVCenter)
        self._update_ffmpeg_status_label()
        ffmpeg_layout.addLayout(ffmpeg_status_row)
        ffmpeg_vbox.addWidget(self.ffmpeg_box)

        self.toolchains_box = QGroupBox(_escape_qt_amp(t("drawer.toolchains_title", "Optional Toolchains")))
        tc_layout = QVBoxLayout(self.toolchains_box)
        tc_layout.setContentsMargins(16, 18, 16, 16)
        tc_layout.setSpacing(8)
        saved_tc_paths = dict(self._config.get("toolchain_paths", {}) or {})
        if detected_ffmpeg and "ffmpeg" not in saved_tc_paths:
            saved_tc_paths["ffmpeg"] = detected_ffmpeg
        self.toolchains_widget = OptionalToolchainsWidget(overrides=saved_tc_paths, parent=self.toolchains_box)
        self.toolchains_widget.toolchain_path_changed.connect(self._on_toolchain_path_changed)
        tc_layout.addWidget(self.toolchains_widget)
        ffmpeg_vbox.addWidget(self.toolchains_box)

        self.lib_box = QGroupBox(_escape_qt_amp(t("drawer.lib_card_title", "yt-dlp & Core Libraries")))
        lib_layout = QVBoxLayout(self.lib_box)
        lib_layout.setContentsMargins(16, 18, 16, 16)
        lib_layout.setSpacing(12)
        self.lib_desc_lbl = QLabel(t("drawer.lib_card_desc", "Check for extractor and downloader dependency updates"))
        self.lib_desc_lbl.setObjectName("muted")
        self.lib_desc_lbl.setWordWrap(True)
        self.check_library_btn = QPushButton(t("advanced.check_library", "Check library updates"))
        self.check_library_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.check_library_btn.setToolTip("Check for online updates to yt-dlp and FFmpeg core modules.")
        self.check_library_btn.clicked.connect(self._show_updates_dialog)
        lib_layout.addWidget(self.lib_desc_lbl)
        lib_layout.addWidget(self.check_library_btn, 0, Qt.AlignmentFlag.AlignLeft)
        ffmpeg_vbox.addWidget(self.lib_box)

        self.storage_deps_box = QGroupBox(
            _escape_qt_amp(t("plugins.storage_deps_title", "Storage & Dependencies"))
        )
        storage_deps_layout = QVBoxLayout(self.storage_deps_box)
        storage_deps_layout.setContentsMargins(16, 18, 16, 16)
        storage_deps_layout.setSpacing(8)
        self.storage_deps_widget = StorageDependenciesWidget(
            self.dep_manager,
            parent=self.storage_deps_box,
        )
        self.storage_deps_widget.updates_checked.connect(self._on_dep_updates_checked)
        self.storage_deps_widget.deps_mutated.connect(self._on_deps_mutated)
        storage_deps_layout.addWidget(self.storage_deps_widget)
        ffmpeg_vbox.addWidget(self.storage_deps_box)

        return auth_page, convert_page, ffmpeg_page

    def _connect_ui(self):
        self.url_text.textChanged.connect(self._schedule_preview)
        self.url_text.textChanged.connect(self._refresh_download_plan_pill)
        self.video_radio.toggled.connect(self._sync_format_controls)
        self.quality_combo.currentIndexChanged.connect(self._on_manual_option_changed)
        self.output_format_combo.currentIndexChanged.connect(self._on_manual_option_changed)
        self.output_path.textChanged.connect(self._refresh_download_plan_pill)
        self.single_only_check.toggled.connect(self._refresh_download_plan_pill)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_combo_changed)
        self.cookie_file_input.textChanged.connect(self._invalidate_cookie_consent)
        self.browse_button.clicked.connect(self._choose_output_folder)
        self.open_folder_button.clicked.connect(self._open_output_folder)
        self.download_button.clicked.connect(self._start_download)
        self.pause_resume_button.clicked.connect(self._toggle_pause_resume_queue)
        self.cancel_button.clicked.connect(self._cancel_download)
        self.log_box.textChanged.connect(self._update_dock_counts)

        self.max_concurrent_spin.valueChanged.connect(self._update_advanced_override_indicators)
        self.speed_limit_combo.currentIndexChanged.connect(self._on_speed_limit_combo_changed)
        self.speed_limit_custom_spin.valueChanged.connect(self._update_advanced_override_indicators)
        self.batch_pacing_combo.currentIndexChanged.connect(self._on_batch_pacing_changed)
        self.post_queue_action_combo.currentIndexChanged.connect(self._on_post_queue_action_changed)

        # Track advanced override counts live
        for line_edit in (
            self.ffmpeg_path_input,
            self.cookie_file_input,
            self.proxy_input,
            self.sub_lang_input,
            self.format_id_input,
            self.video_bitrate_input,
            self.start_time_input,
            self.end_time_input,
            self.pattern_input,
        ):
            line_edit.textChanged.connect(self._update_advanced_override_indicators)
        for line_edit in (self.format_id_input, self.video_bitrate_input):
            line_edit.textChanged.connect(self._on_manual_option_changed)
        self.ffmpeg_path_input.textChanged.connect(self._update_ffmpeg_status_label)
        for combo in (
            self.cookie_browser_combo,
            self.duplicate_policy_combo,
            self.shorts_filter_combo,
            self.sponsorblock_mode_combo,
            self.video_codec_combo,
            self.resolution_combo,
            self.frame_rate_combo,
            self.sample_rate_combo,
            self.channel_combo,
            self.compression_combo,
        ):
            combo.currentIndexChanged.connect(self._update_advanced_override_indicators)
        for combo in (
            self.video_codec_combo,
            self.resolution_combo,
            self.frame_rate_combo,
            self.sample_rate_combo,
            self.channel_combo,
            self.compression_combo,
        ):
            combo.currentIndexChanged.connect(self._on_manual_option_changed)
        self.sponsorblock_mode_combo.currentIndexChanged.connect(
            self._sync_sponsorblock_categories_enabled
        )
        for cb in getattr(self, "sponsorblock_category_checks", {}).values():
            cb.toggled.connect(self._refresh_download_plan_pill)
        for check in (
            self.remember_cookie_path_check,
            self.download_subs_check,
            self.auto_subs_check,
            self.embed_metadata_check,
            self.embed_thumb_check,
            self.live_start_check,
            self.embed_chapters_check,
            self.split_chapters_check,
            self.force_reencode_check,
            self.clean_sidecars_check,
        ):
            check.toggled.connect(self._update_advanced_override_indicators)
        for check in (
            self.embed_metadata_check,
            self.embed_thumb_check,
            self.embed_chapters_check,
            self.force_reencode_check,
        ):
            check.toggled.connect(self._on_manual_option_changed)

    def _restore_settings(self):
        self._restoring_settings = True
        try:
            self._config["custom_presets"] = sanitize_custom_presets(
                self._config.get("custom_presets", [])
            )
            saved_preset_id = str(self._config.get("active_preset_id") or "").strip()
            if saved_preset_id and get_preset_by_id(saved_preset_id, self._config["custom_presets"]) is None:
                saved_preset_id = ""
            self._active_preset_id = saved_preset_id

            is_audio = self._config.get("format", "video") == "audio"
            with QSignalBlocker(self.video_radio), QSignalBlocker(self.audio_radio):
                if is_audio:
                    self.audio_radio.setChecked(True)
                else:
                    self.video_radio.setChecked(True)
            self._sync_format_controls(not is_audio)
            with QSignalBlocker(self.quality_combo):
                self._set_combo_value(self.quality_combo, self._config.get("quality"))
            with QSignalBlocker(self.output_format_combo):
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
            raw_conc = self._config.get("max_concurrent_downloads", 3)
            if isinstance(raw_conc, bool):
                conc_val = 3
            else:
                try:
                    conc_val = max(1, min(8, int(raw_conc)))
                except (TypeError, ValueError):
                    conc_val = 3
            self.max_concurrent_spin.setValue(conc_val)
            self._apply_speed_limit_kbps_to_ui(self._config.get("speed_limit_kbps", 0))
            bp_mode = normalize_batch_pacing(self._config.get("batch_pacing", "auto"))
            bp_idx = self.batch_pacing_combo.findData(bp_mode)
            self.batch_pacing_combo.setCurrentIndex(bp_idx if bp_idx >= 0 else 0)
            pq_action = normalize_post_queue_action(self._config.get("post_queue_action", "none"))
            pq_idx = self.post_queue_action_combo.findData(pq_action)
            self.post_queue_action_combo.setCurrentIndex(pq_idx if pq_idx >= 0 else 0)
            self.download_subs_check.setChecked(self._config.get("embed_subtitles", self._config.get("subtitles", False)))
            self.auto_subs_check.setChecked(self._config.get("auto_subtitles", False))
            self.sub_lang_input.setText(self._config.get("subtitle_langs", self._config.get("subtitle_languages", "en.*")))
            self.embed_metadata_check.setChecked(self._config.get("embed_metadata", True))
            self.embed_thumb_check.setChecked(self._config.get("embed_thumbnail", False))
            self.live_start_check.setChecked(self._config.get("live_start_from_beginning", self._config.get("live_from_start", False)))
            self.format_id_input.setText(self._config.get("exact_format_id", self._config.get("format_id", "")))
            dup_policy = str(self._config.get("duplicate_policy") or "skip").strip().lower()
            dup_idx = self.duplicate_policy_combo.findData(dup_policy)
            self.duplicate_policy_combo.setCurrentIndex(dup_idx if dup_idx >= 0 else 0)
            sf_mode = normalize_shorts_filter(self._config.get("shorts_filter", "all"))
            sf_idx = self.shorts_filter_combo.findData(sf_mode)
            self.shorts_filter_combo.setCurrentIndex(sf_idx if sf_idx >= 0 else 0)
            sb_mode = normalize_sponsorblock_mode(self._config.get("sponsorblock_mode", "off"))
            sb_idx = self.sponsorblock_mode_combo.findData(sb_mode)
            self.sponsorblock_mode_combo.setCurrentIndex(sb_idx if sb_idx >= 0 else 0)
            if "sponsorblock_categories" in self._config:
                sb_cats = normalize_sponsorblock_categories(self._config.get("sponsorblock_categories"))
            else:
                sb_cats = list(DEFAULT_SPONSORBLOCK_CATEGORIES)
            sb_cat_set = set(sb_cats)
            for cat_key, cb in self.sponsorblock_category_checks.items():
                cb.setChecked(cat_key in sb_cat_set)
            self._sync_sponsorblock_categories_enabled()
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
            self.embed_chapters_check.setChecked(bool(self._config.get("embed_chapters", True)))
            self.split_chapters_check.setChecked(bool(self._config.get("split_chapters", False)))
            self.force_reencode_check.setChecked(bool(self._config.get("force_reencode", False)))
            self.clean_sidecars_check.setChecked(self._config.get("clean_sidecars", True))
            if self._converter_widget is not None:
                self._converter_widget.set_selected_device_id(
                    self._config.get("converter_device", "auto")
                )
        finally:
            self._restoring_settings = False
        self._rebuild_preset_combo()
        if hasattr(self, "audio_alerts_act"):
            self.audio_alerts_act.blockSignals(True)
            self.audio_alerts_act.setChecked(bool(self._config.get("audio_alerts", True)))
            self.audio_alerts_act.blockSignals(False)
        for act_name, cfg_key, default_val in (
            ("minimize_to_tray_act", "minimize_to_tray", False),
            ("tray_notifications_act", "tray_notifications", True),
            ("prevent_sleep_act", "prevent_sleep", True),
            ("clipboard_watcher_act", "clipboard_watcher_enabled", False),
            ("developer_mode_act", "developer_mode", False),
        ):
            act = getattr(self, act_name, None)
            if act is not None:
                act.blockSignals(True)
                act.setChecked(bool(self._config.get(cfg_key, default_val)))
                act.blockSignals(False)

        watcher_enabled = bool(self._config.get("clipboard_watcher_enabled", False))
        watcher_auto = bool(self._config.get("clipboard_auto_start", False))
        if hasattr(self, "clipboard_watcher"):
            self.clipboard_watcher.set_auto_start(watcher_auto)
            self.clipboard_watcher.set_enabled(watcher_enabled)
        if hasattr(self, "transfer_status") and hasattr(self.transfer_status, "set_clipboard_watcher_active"):
            self.transfer_status.set_clipboard_watcher_active(watcher_enabled)

        dev_enabled = bool(self._config.get("developer_mode", False))
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_developer_mode(dev_enabled)
        if not dev_enabled and hasattr(self, "page_stack") and self.page_stack.currentIndex() == 2:
            self.set_active_page(0)

        if hasattr(i18n, "apply_layout_direction"):
            i18n.apply_layout_direction()
        self._update_options_summary()
        self._update_advanced_override_indicators()
        self._update_dock_counts()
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
            if self._persist_settings and self._should_persist_history():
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
        tokens = theme_palette_tokens(self._active_theme_colors())
        path = self.ffmpeg_path_input.text().strip()
        ready = bool(path and os.path.exists(path))
        dot = getattr(self, "_ffmpeg_status_dot", None)
        if ready:
            self.ffmpeg_status_label.setText(f"{t('drawer.ffmpeg_using', 'Using FFmpeg')}: {path}")
            set_stylesheet_if_changed(
                self.ffmpeg_status_label, f"color: {tokens['success']}; font-weight: 500;"
            )
            if dot is not None:
                set_stylesheet_if_changed(
                    dot, f"background: {tokens['success']}; border-radius: 4px; border: none;"
                )
        else:
            self.ffmpeg_status_label.setText(
                f"{t('drawer.ffmpeg_missing', 'FFmpeg not detected')} — system PATH will be used."
            )
            set_stylesheet_if_changed(
                self.ffmpeg_status_label, f"color: {tokens['warning']}; font-weight: 500;"
            )
            if dot is not None:
                set_stylesheet_if_changed(
                    dot, f"background: {tokens['warning']}; border-radius: 4px; border: none;"
                )
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_ffmpeg_ready(ready)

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
        with QSignalBlocker(self.quality_combo), QSignalBlocker(self.output_format_combo):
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
        for btn, is_active in ((self.video_radio, bool(video_selected)), (self.audio_radio, not bool(video_selected))):
            btn.setProperty("active", "true" if is_active else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._update_options_summary()
        if not getattr(self, "_applying_preset", False) and not getattr(self, "_restoring_settings", False):
            self._on_manual_option_changed()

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
            "shorts_filter": str(self.shorts_filter_combo.currentData() or "all"),
            "max_concurrent_downloads": int(self.max_concurrent_spin.value()),
            "batch_pacing": normalize_batch_pacing(self.batch_pacing_combo.currentData()),
            "speed_limit_kbps": self._current_speed_limit_kbps(),
            "post_queue_action": normalize_post_queue_action(
                str(self.post_queue_action_combo.currentData() or "none")
            ),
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
            "duplicate_policy": str(self.duplicate_policy_combo.currentData() or "skip"),
            "sponsorblock_mode": str(self.sponsorblock_mode_combo.currentData() or "off"),
            "sponsorblock_categories": self._selected_sponsorblock_categories(),
            "embed_chapters": self.embed_chapters_check.isChecked(),
            "split_chapters": self.split_chapters_check.isChecked(),
            "force_reencode": self.force_reencode_check.isChecked(),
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
            "converter_device": (
                self._converter_widget.selected_device_id()
                if self._converter_widget is not None
                else str(self._config.get("converter_device", "auto") or "auto")
            ),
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
            "clipboard_watcher_enabled": self._is_clipboard_watcher_enabled(),
            "clipboard_auto_start": bool(self._config.get("clipboard_auto_start", False)),
            "developer_mode": self._is_developer_mode_enabled(),
            "last_update_check": last_update_check,
            "custom_presets": sanitize_custom_presets(self._config.get("custom_presets", [])),
            "active_preset_id": str(getattr(self, "_active_preset_id", "") or "").strip(),
        }

    def _on_toolchain_path_changed(self, key: str, path: str) -> None:
        tc_paths = dict(self._config.get("toolchain_paths", {}) or {})
        if path:
            tc_paths[key] = path
        else:
            tc_paths.pop(key, None)
        self._config["toolchain_paths"] = tc_paths
        if key == "ffmpeg" and hasattr(self, "ffmpeg_path_input"):
            self.ffmpeg_path_input.setText(path)
        self._persist_settings()

    def _on_converter_device_changed(self, device_id: str) -> None:
        if getattr(self, "_restoring_settings", False):
            return
        self._config["converter_device"] = str(device_id or "auto").strip() or "auto"
        if self._persist_settings:
            self._save_settings()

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

    def _is_clipboard_watcher_enabled(self) -> bool:
        if hasattr(self, "clipboard_watcher_act"):
            return bool(self.clipboard_watcher_act.isChecked())
        return bool(self._config.get("clipboard_watcher_enabled", False))

    def _on_clipboard_watcher_toggled(self, checked: bool):
        enabled = bool(checked)
        self._config["clipboard_watcher_enabled"] = enabled
        if hasattr(self, "clipboard_watcher"):
            self.clipboard_watcher.set_enabled(enabled)
        if hasattr(self, "transfer_status") and hasattr(self.transfer_status, "set_clipboard_watcher_active"):
            self.transfer_status.set_clipboard_watcher_active(enabled)
        self._save_settings()
        state = "enabled" if enabled else "disabled"
        self.log_box.appendPlainText(f"[INFO] Smart Clipboard Watcher {state}.")

    def suppress_clipboard_watcher(self):
        watcher = getattr(self, "clipboard_watcher", None)
        if watcher is not None:
            watcher.suppress_next_change()

    def _on_clipboard_queue_requested(self, url: str):
        cleaned = str(url or "").strip()
        if not cleaned:
            return
        added = self._append_urls_to_box([cleaned], log_prefix="Clipboard")
        if added and not self._preview_timer.isActive():
            self._schedule_preview()
        platform = detect_platform_label(cleaned) or "Media"
        self._show_inline_toast(
            t("clipboard.queued_toast", "Added {platform} link to queue", platform=platform)
        )

    def _on_clipboard_download_requested(self, url: str):
        cleaned = str(url or "").strip()
        if not cleaned:
            return
        self._append_urls_to_box([cleaned], log_prefix="Clipboard")
        # Never switch active tab away from Images while user is on Images tab
        on_images_tab = (
            hasattr(self, "page_stack")
            and self._images_widget is not None
            and self.page_stack.currentWidget() is self._images_widget
        )
        if not on_images_tab:
            self.set_active_page(0)
        if not self._is_downloading():
            self._start_download()

    def _selected_sponsorblock_categories(self) -> list[str]:
        checks = getattr(self, "sponsorblock_category_checks", {})
        return [cat for cat in SPONSORBLOCK_CATEGORIES if checks.get(cat) is not None and checks[cat].isChecked()]

    def _sync_sponsorblock_categories_enabled(self, *_args):
        combo = getattr(self, "sponsorblock_mode_combo", None)
        mode = str(combo.currentData() or "off") if combo is not None else "off"
        enabled = mode != "off"
        for cb in getattr(self, "sponsorblock_category_checks", {}).values():
            cb.setEnabled(enabled)

    def _is_developer_mode_enabled(self) -> bool:
        if os.environ.get("AMEBA_DEV_UI", "").strip() == "1":
            return True
        if hasattr(self, "developer_mode_act"):
            return bool(self.developer_mode_act.isChecked())
        return bool(self._config.get("developer_mode", False))

    def _on_developer_mode_toggled(self, checked: bool):
        enabled = bool(checked)
        self._config["developer_mode"] = enabled
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_developer_mode(enabled)
        if not enabled and hasattr(self, "page_stack") and self.page_stack.currentIndex() == 2:
            self.set_active_page(0)
        if self._persist_settings:
            self._save_settings()
        state = "enabled" if enabled else "disabled"
        self.log_box.appendPlainText(f"[INFO] Developer Mode {state}.")

    def _save_settings(self):
        if not self._persist_settings or not self._should_persist_history():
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

    def _replace_lazy_page(self, index: int, widget: QWidget) -> None:
        old = self.page_stack.widget(index)
        if old is widget:
            return
        was_current = self.page_stack.currentIndex() == index
        self.page_stack.insertWidget(index, widget)
        if old is not None:
            self.page_stack.removeWidget(old)
            old.deleteLater()
        self._lazy_placeholders.pop(index, None)
        if was_current:
            self.page_stack.setCurrentIndex(index)

    def _apply_mounted_page_state(self, index: int, widget: QWidget) -> None:
        active_theme = self._active_theme_colors()
        self._set_widget_private_mode(widget, self._is_private_mode())
        app = QApplication.instance()
        if app is not None:
            widget.setLayoutDirection(app.layoutDirection())
        if hasattr(widget, "retranslate_ui"):
            widget.retranslate_ui()
        if hasattr(widget, "refresh_theme"):
            widget.refresh_theme(active_theme)
        sync_widget_tree_palettes(widget, active_theme)
        self._dirty_theme_pages.discard(index)
        self._dirty_locale_pages.discard(index)

    def _flush_dirty_page_state(self, index: int, widget: QWidget) -> None:
        if index in self._dirty_locale_pages:
            self._dirty_locale_pages.discard(index)
            app = QApplication.instance()
            if app is not None:
                widget.setLayoutDirection(app.layoutDirection())
            if hasattr(widget, "retranslate_ui"):
                widget.retranslate_ui()
        if index in self._dirty_theme_pages:
            self._dirty_theme_pages.discard(index)
            active_theme = self._active_theme_colors()
            self._set_widget_private_mode(widget, self._is_private_mode())
            if hasattr(widget, "refresh_theme"):
                widget.refresh_theme(active_theme)
            sync_widget_tree_palettes(widget, active_theme)

    def _mounted_lazy_pages(self) -> tuple[tuple[int, QWidget | None], ...]:
        pages: list[tuple[int, QWidget | None]] = [
            (1, self._account_widget),
            (2, self._test_inbox_widget),
            (3, self._converter_widget),
            (4, self._images_widget),
            (5, self._plugins_widget),
        ]
        if hasattr(self, "page_stack"):
            for pid in list(self._dynamic_plugin_loaded):
                widget = self._dynamic_plugin_pages.get(pid)
                if widget is not None and _is_qt_valid(widget):
                    idx = self.page_stack.indexOf(widget)
                    if idx >= 0:
                        pages.append((idx, widget))
        return tuple(pages)

    def _ensure_account_widget(self):
        if self._account_widget is None:
            from .account_panel import AccountSessionWidget

            widget = AccountSessionWidget(self)
            self._account_widget = widget
            if hasattr(self, "page_stack"):
                self._replace_lazy_page(1, widget)
            if hasattr(self, "nav_rail"):
                widget.session_count_changed.connect(self.nav_rail.set_session_count)
                if hasattr(widget, "table"):
                    self.nav_rail.set_session_count(widget.table.rowCount())
            self._apply_mounted_page_state(1, widget)
        else:
            self._flush_dirty_page_state(1, self._account_widget)
        return self._account_widget

    def _ensure_test_inbox_widget(self):
        if self._test_inbox_widget is None:
            from .mailpit_inbox import MailpitTestInboxWidget

            widget = MailpitTestInboxWidget(self)
            self._test_inbox_widget = widget
            if hasattr(self, "page_stack"):
                self._replace_lazy_page(2, widget)
            if hasattr(self, "nav_rail"):
                widget.server_status_changed.connect(self.nav_rail.set_mailpit_online)
            self._apply_mounted_page_state(2, widget)
        else:
            self._flush_dirty_page_state(2, self._test_inbox_widget)
        return self._test_inbox_widget

    def _ensure_converter_widget(self):
        if self._converter_widget is None:
            from .converter_widget import ConverterWorkspaceWidget

            conv_ctx = self.plugin_host.get_active_context("ameba.converter")
            widget = ConverterWorkspaceWidget(
                self,
                plugin_ctx=conv_ctx,
                plugin_host=self.plugin_host,
            )
            self._converter_widget = widget
            if hasattr(self, "page_stack"):
                self._replace_lazy_page(3, widget)
            if hasattr(self, "nav_rail"):
                widget.staged_count_changed.connect(self.nav_rail.set_converter_count)
            widget.device_changed.connect(self._on_converter_device_changed)
            widget.optional_dep_installed.connect(lambda _dep: self._on_deps_mutated())
            widget.set_selected_device_id(self._config.get("converter_device", "auto"))
            self._apply_mounted_page_state(3, widget)
            widget.refresh_viewer_integration()
        else:
            self._converter_widget.set_plugin_context(
                self.plugin_host.get_active_context("ameba.converter")
            )
            self._converter_widget.set_plugin_host(self.plugin_host)
            self._flush_dirty_page_state(3, self._converter_widget)
        return self._converter_widget

    def _ensure_images_widget(self):
        if self._images_widget is None:
            from .images_widget import ImagesWorkspaceWidget

            widget = ImagesWorkspaceWidget(self, plugin_host=self.plugin_host)
            self._images_widget = widget
            if hasattr(self, "page_stack"):
                self._replace_lazy_page(4, widget)
            if hasattr(self, "nav_rail"):
                widget.discovered_count_changed.connect(self.nav_rail.set_images_count)
            self._apply_mounted_page_state(4, widget)
            widget.refresh_viewer_integration()
        else:
            self._images_widget.set_plugin_host(self.plugin_host)
            self._flush_dirty_page_state(4, self._images_widget)
        return self._images_widget

    def _ensure_plugins_widget(self):
        if self._plugins_widget is None:
            widget = PluginsPage(self.plugin_host, self.dep_manager, parent=self)
            self._plugins_widget = widget
            if hasattr(self, "page_stack"):
                self._replace_lazy_page(5, widget)
            widget.install_status_changed.connect(self._on_plugin_install_status_changed)
            widget.active_installs_changed.connect(self._on_plugin_active_installs_changed)
            widget.plugins_mutated.connect(self._on_plugins_mutated)
            self._apply_mounted_page_state(5, widget)
            pending_notice = getattr(self, "_pending_plugin_crash_notice", "")
            if pending_notice:
                widget._set_feedback(pending_notice)
                self._pending_plugin_crash_notice = ""
        else:
            self._flush_dirty_page_state(5, self._plugins_widget)
        return self._plugins_widget

    def _on_plugin_install_status_changed(self, status_text: str, progress_pct: float, active: bool) -> None:
        if self._download_worker is not None and self._download_worker.isRunning():
            return
        if hasattr(self, "transfer_status"):
            self.transfer_status.set_transfer_state(
                status=status_text if active or status_text else t("home.status_idle", "Ready"),
                download_rate="0 B/s",
                upload_rate="0 B/s",
                transferred="0 B",
                eta="—",
                progress=progress_pct,
            )

    def _on_plugin_active_installs_changed(self, count: int) -> None:
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_plugins_status(installing=count)

    def _on_dep_updates_checked(self, count: int) -> None:
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_plugins_status(updates=count)

    def _on_plugins_mutated(self) -> None:
        if hasattr(self, "storage_deps_widget"):
            self.storage_deps_widget.refresh()

    def _on_deps_mutated(self) -> None:
        if self._plugins_widget is not None:
            self._plugins_widget.refresh_data()
        if hasattr(self, "storage_deps_widget"):
            self.storage_deps_widget.refresh()

    def _on_plugin_host_event_raw(self, event: str, plugin_id: str, details: dict) -> None:
        """Thread-safe PluginHost observer trampoline onto Qt GUI thread."""
        if not _is_qt_valid(self):
            return
        try:
            self._plugin_host_event_signal.emit(str(event), str(plugin_id), dict(details or {}))
        except RuntimeError:
            pass

    def _handle_plugin_host_event(self, event: str, plugin_id: str, details: object) -> None:
        if not _is_qt_valid(self) or not hasattr(self, "nav_rail") or not hasattr(self, "page_stack"):
            return
        details_dict = details if isinstance(details, dict) else {}
        if event in ("activated", "deactivated", "installed", "removed", "sideloaded", "tab_order_changed", "error"):
            self._bind_core_plugin_instances()
            self._sync_plugin_workspace_tabs()
            if event in ("installed", "removed") and hasattr(self, "storage_deps_widget"):
                self.storage_deps_widget.refresh()
            if event in ("error", "deactivated", "activated", "installed", "removed"):
                if self._plugins_widget is not None and _is_qt_valid(self._plugins_widget):
                    self._plugins_widget.refresh_data()
            if event == "error" and details_dict.get("phase") == "create_widget":
                manifest = self.plugin_host.get_manifest(plugin_id)
                plugin_name = _localized_plugin_title(manifest) if manifest is not None else plugin_id
                err_text = str(details_dict.get("error") or "").splitlines()[0]
                notice = t(
                    "plugins.widget_crash_notice",
                    "{name} crashed while opening and was disabled: {error}",
                    name=plugin_name,
                    error=err_text,
                )
                if self._plugins_widget is not None and _is_qt_valid(self._plugins_widget):
                    self._plugins_widget._set_feedback(notice)
                else:
                    self._pending_plugin_crash_notice = notice
        if event in ("activated", "deactivated", "installed", "removed", "sideloaded", "commands_changed"):
            active_palette = getattr(self, "_active_command_palette", None)
            if active_palette is not None and _is_qt_valid(active_palette):
                active_palette.set_commands(self._build_command_palette_items())
            if self._converter_widget is not None and _is_qt_valid(self._converter_widget):
                self._converter_widget.refresh_viewer_integration()
            if self._images_widget is not None and _is_qt_valid(self._images_widget):
                self._images_widget.refresh_viewer_integration()

    def _bind_core_plugin_instances(self) -> None:
        """Bind host navigation/widget callbacks to active core built-in plugin wrappers."""
        bindings = {
            "ameba.downloader": (
                lambda: self.set_active_page(0),
                lambda _ctx: getattr(self, "content_scroll", None),
            ),
            "ameba.images": (
                lambda: self.set_active_page(4),
                lambda _ctx: self._ensure_images_widget(),
            ),
            "ameba.converter": (
                lambda: self.set_active_page(3),
                lambda _ctx: self._ensure_converter_widget(),
            ),
        }
        for pid, (open_cb, widget_factory) in bindings.items():
            inst = self.plugin_host.get_active_instance(pid)
            if inst is not None and hasattr(inst, "bind_host"):
                try:
                    inst.bind_host(open_callback=open_cb, widget_factory=widget_factory)
                except Exception as exc:
                    logger.debug("Failed binding host callbacks for %s: %s", pid, exc)
        if self._converter_widget is not None and _is_qt_valid(self._converter_widget):
            self._converter_widget.set_plugin_context(
                self.plugin_host.get_active_context("ameba.converter")
            )
            self._converter_widget.refresh_viewer_integration()
        if self._images_widget is not None and _is_qt_valid(self._images_widget):
            self._images_widget.refresh_viewer_integration()
        fv_inst = self.plugin_host.get_active_instance("ameba.file_viewer")
        if fv_inst is not None and hasattr(fv_inst, "bind_host"):
            try:
                fv_inst.bind_host(
                    theme_getter=self._active_theme_colors,
                    ameba_ipc_getter=self.get_ameba_ipc_pipe,
                )
            except Exception as exc:
                logger.debug("Failed binding host callbacks for ameba.file_viewer: %s", exc)

    def _resolve_dynamic_plugin_icon(self, manifest: PluginManifest) -> tuple[Path | None, str]:
        icon_path: Path | None = None
        plugin_dir = self.plugin_host.get_plugin_dir(manifest.id)
        if plugin_dir is not None and manifest.icon:
            try:
                root = plugin_dir.resolve()
                candidate = (root / manifest.icon).resolve()
                if candidate.is_relative_to(root) and candidate.is_file():
                    icon_path = candidate
            except OSError:
                icon_path = None
        stem = Path(manifest.icon).stem.lower() if manifest.icon else ""
        fallback = stem if stem and stem != "icon" else "puzzle"
        return icon_path, fallback

    def _resync_dynamic_tab_indices(self) -> None:
        for pid, widget in list(self._dynamic_plugin_pages.items()):
            if not _is_qt_valid(widget):
                continue
            idx = self.page_stack.indexOf(widget)
            if idx >= 0:
                self.nav_rail.update_plugin_tab_index(pid, idx)

    def _fallback_from_hidden_page(self, *, exclude_indices: set[int] | None = None) -> None:
        """Switch canvas to the next visible workspace tab (or Sessions / PluginsPage)."""
        excluded = set(exclude_indices or ())
        while True:
            candidates = [
                idx for idx in self.nav_rail.visible_workspace_indices() if idx not in excluded
            ]
            if not candidates:
                break
            target = candidates[0]
            excluded.add(target)
            if target < 0 or target >= self.page_stack.count():
                continue
            if not self._ensure_page_widget(target):
                continue
            if target >= self.page_stack.count():
                continue
            if self.page_stack.currentIndex() != target:
                self.page_stack.setCurrentIndex(target)
            self.nav_rail.set_active_index(target)
            return

        # Guaranteed safe fallback: Sessions (1) or PluginsPage (5)
        for safe_idx in (1, 5):
            if safe_idx < self.page_stack.count() and self._ensure_page_widget(safe_idx):
                if self.page_stack.currentIndex() != safe_idx:
                    self.page_stack.setCurrentIndex(safe_idx)
                self.nav_rail.set_active_index(safe_idx)
                return

    def _sync_plugin_workspace_tabs(self) -> None:
        """Synchronize built-in and dynamic ``workspace_tab`` plugins with NavigationRail & QStackedWidget."""
        if not hasattr(self, "nav_rail") or not hasattr(self, "page_stack"):
            return

        need_fallback = False
        current_idx = self.page_stack.currentIndex()
        current_widget = self.page_stack.currentWidget()

        # 1. Core built-in plugins: hot-toggle visibility (default visible when not tracked by custom host)
        for pid, fixed_idx in _CORE_PLUGIN_PAGE_INDEX.items():
            rec = self.plugin_host.get_record(pid)
            visible = True if rec is None else bool(rec.enabled)
            self.nav_rail.set_builtin_plugin_visible(pid, visible)
            if not visible and current_idx == fixed_idx:
                need_fallback = True

        # 2. Dynamic non-core workspace_tab plugins
        desired_dynamic: list[PluginManifest] = []
        for manifest in self.plugin_host.get_sidebar_tabs():
            if manifest.id in _CORE_PLUGIN_PAGE_INDEX:
                continue
            if not self.plugin_host.is_active(manifest.id):
                continue
            desired_dynamic.append(manifest)
        desired_ids = {m.id for m in desired_dynamic}

        # Dispose deactivated or removed dynamic plugin tabs
        removed_any = False
        for pid in list(self._dynamic_plugin_pages.keys()):
            if pid in desired_ids:
                continue
            widget = self._dynamic_plugin_pages.pop(pid)
            self._dynamic_plugin_loaded.discard(pid)
            self.nav_rail.remove_plugin_tab(pid)
            if widget is current_widget:
                need_fallback = True
            if _is_qt_valid(widget):
                if hasattr(widget, "shutdown"):
                    try:
                        widget.shutdown()
                    except Exception as exc:
                        logger.debug("Plugin widget %s shutdown failed: %s", pid, exc)
                self.page_stack.removeWidget(widget)
                widget.hide()
                widget.deleteLater()
            removed_any = True

        if removed_any:
            self._resync_dynamic_tab_indices()

        # Add or refresh active dynamic plugin tabs (lazy placeholder until first click)
        for manifest in desired_dynamic:
            pid = manifest.id
            title = _localized_plugin_title(manifest)
            icon_path, fallback_icon = self._resolve_dynamic_plugin_icon(manifest)
            if pid not in self._dynamic_plugin_pages:
                placeholder = QWidget(self.page_stack)
                placeholder.setObjectName(f"DynamicPluginPlaceholder_{pid}")
                page_idx = self.page_stack.addWidget(placeholder)
                self._dynamic_plugin_pages[pid] = placeholder
                btn = self.nav_rail.add_plugin_tab(
                    pid,
                    page_idx,
                    title,
                    icon_path=icon_path,
                    icon_name=fallback_icon,
                )
                if hasattr(self, "main_tab_widget"):
                    self.main_tab_widget.setTabText(page_idx, title)
                    self.main_tab_widget.setTabIcon(page_idx, btn.icon())
            else:
                widget = self._dynamic_plugin_pages[pid]
                page_idx = self.page_stack.indexOf(widget)
                if page_idx >= 0:
                    btn = self.nav_rail.add_plugin_tab(
                        pid,
                        page_idx,
                        title,
                        icon_path=icon_path,
                        icon_name=fallback_icon,
                    )
                    if hasattr(self, "main_tab_widget"):
                        self.main_tab_widget.setTabText(page_idx, title)
                        self.main_tab_widget.setTabIcon(page_idx, btn.icon())

        self.nav_rail.reorder_plugin_tabs([m.id for m in desired_dynamic])

        if need_fallback:
            self._fallback_from_hidden_page()
        else:
            # Keep active highlight synchronized if indices shifted
            cur = self.page_stack.currentIndex()
            if cur >= 0:
                self.nav_rail.set_active_index(cur)

    def _dynamic_plugin_id_for_index(self, idx: int) -> str | None:
        if not hasattr(self, "page_stack"):
            return None
        widget = self.page_stack.widget(idx)
        if widget is None:
            return None
        for pid, page_widget in self._dynamic_plugin_pages.items():
            if page_widget is widget:
                return pid
        return None

    def _ensure_dynamic_plugin_widget(self, plugin_id: str) -> bool:
        """Lazily mount a dynamic ``workspace_tab`` plugin widget with crash containment."""
        if plugin_id in self._dynamic_plugin_loaded:
            existing = self._dynamic_plugin_pages.get(plugin_id)
            if existing is not None and _is_qt_valid(existing):
                idx = self.page_stack.indexOf(existing)
                if idx >= 0:
                    self._flush_dirty_page_state(idx, existing)
                return True

        placeholder = self._dynamic_plugin_pages.get(plugin_id)
        if placeholder is None or not _is_qt_valid(placeholder):
            return False

        widget = self.plugin_host.get_or_create_widget(plugin_id)
        if widget is None or not isinstance(widget, QWidget):
            if self.plugin_host.is_active(plugin_id):
                returned_type = "None" if widget is None else type(widget).__name__
                err_msg = (
                    f"TypeError: create_widget() for '{plugin_id}' returned "
                    f"{returned_type}, expected QWidget"
                )
                self.plugin_host.record_plugin_error(
                    plugin_id,
                    err_msg,
                    phase="create_widget",
                    deactivate=True,
                )
            if self._plugins_widget is not None and _is_qt_valid(self._plugins_widget):
                self._plugins_widget.refresh_data()
            self._sync_plugin_workspace_tabs()
            return False

        idx = self.page_stack.indexOf(placeholder)
        if idx < 0:
            idx = self.page_stack.addWidget(widget)
        else:
            self.page_stack.insertWidget(idx, widget)
            self.page_stack.removeWidget(placeholder)
            placeholder.deleteLater()

        self._dynamic_plugin_pages[plugin_id] = widget
        self._dynamic_plugin_loaded.add(plugin_id)
        self.nav_rail.update_plugin_tab_index(plugin_id, idx)
        self._apply_mounted_page_state(idx, widget)
        return True

    def _ensure_page_widget(self, idx: int) -> bool:
        if idx == 1:
            self._ensure_account_widget()
            return True
        elif idx == 2:
            self._ensure_test_inbox_widget()
            return True
        elif idx == 3:
            self._ensure_converter_widget()
            return True
        elif idx == 4:
            self._ensure_images_widget()
            return True
        elif idx == 5:
            self._ensure_plugins_widget()
            return True
        elif idx >= 6:
            pid = self._dynamic_plugin_id_for_index(idx)
            if pid is not None:
                return self._ensure_dynamic_plugin_widget(pid)
        return True

    @property
    def account_widget(self):
        return self._ensure_account_widget()

    @property
    def test_inbox_widget(self):
        return self._ensure_test_inbox_widget()

    @property
    def converter_widget(self):
        return self._ensure_converter_widget()

    @property
    def images_widget(self):
        return self._ensure_images_widget()

    @property
    def plugins_widget(self):
        return self._ensure_plugins_widget()

    @property
    def plugins_page(self):
        return self._ensure_plugins_widget()

    def set_active_page(self, page_or_index):
        """Switch the stacked workspace page and keep NavigationRail synced."""
        if not hasattr(self, "page_stack"):
            return
        if isinstance(page_or_index, QWidget):
            idx = self.page_stack.indexOf(page_or_index)
            if idx < 0:
                return
        else:
            idx = int(page_or_index)
        count = self.page_stack.count()
        if count <= 0:
            return
        idx = max(0, min(count - 1, idx))
        prev_idx = self.page_stack.currentIndex()
        if not self._ensure_page_widget(idx) or idx >= self.page_stack.count():
            cur = self.page_stack.currentIndex()
            visible_indices = (
                set(self.nav_rail.visible_workspace_indices())
                if hasattr(self, "nav_rail")
                else set()
            )
            if cur >= 0 and cur != idx and cur in visible_indices:
                if hasattr(self, "nav_rail"):
                    self.nav_rail.set_active_index(cur)
            elif prev_idx >= 0 and prev_idx != idx and prev_idx < self.page_stack.count() and prev_idx in visible_indices:
                if self.page_stack.currentIndex() != prev_idx:
                    self.page_stack.setCurrentIndex(prev_idx)
                if hasattr(self, "nav_rail"):
                    self.nav_rail.set_active_index(prev_idx)
            else:
                self._fallback_from_hidden_page(exclude_indices={idx})
            return
        if self.page_stack.currentIndex() != idx:
            self.page_stack.setCurrentIndex(idx)
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_active_index(idx)

    def _toggle_sidebar(self):
        if hasattr(self, "nav_rail"):
            self.nav_rail.toggle_compact()

    def _focus_activity_log(self):
        self.set_active_page(0)
        self._set_dock_tab(1)
        if hasattr(self, "log_box"):
            self.log_box.setFocus()

    def _set_dock_tab(self, index: int):
        idx = 1 if int(index) == 1 else 0
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.set_current_tab(idx)

    def _update_dock_counts(self):
        if getattr(self, "_updating_dock_counts", False):
            return
        self._updating_dock_counts = True
        try:
            q_count = self.queue_table.rowCount() if hasattr(self, "queue_table") else 0
            if hasattr(self, "queue_log_panel"):
                l_count = len(self.queue_log_panel.log_buffer)
                self.queue_log_panel.set_queue_count(q_count)
                if self.queue_log_panel.log_count() != l_count:
                    self.queue_log_panel.set_log_count(l_count)
            if hasattr(self, "queue_empty_overlay"):
                self.queue_empty_overlay.setVisible(q_count == 0)
            if hasattr(self, "nav_rail"):
                self.nav_rail.set_queue_count(q_count)
        finally:
            self._updating_dock_counts = False

    def _set_log_filter(self, mode: str):
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.set_log_filter(mode)
            self._active_log_filter = self.queue_log_panel.active_log_filter()
        self._update_dock_counts()

    def _append_buffered_log(self, text: str):
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.append_log(text)
        self._update_dock_counts()

    def _clear_buffered_log(self):
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.clear_log()
        self._update_dock_counts()

    def _show_inline_toast(self, message: str, duration_ms: int = 3500):
        text = str(message or "").strip()
        if not text:
            return
        if self._inline_toast is None:
            toast = QLabel(self)
            toast.setObjectName("inlineToast")
            toast.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self._inline_toast = toast
        tokens = theme_palette_tokens(self._active_theme_colors())
        self._inline_toast.setStyleSheet(
            f"QLabel#inlineToast {{ background: {tokens['surface_2']}; color: {tokens['text']}; "
            f"border: 1px solid {tokens['border_strong']}; border-radius: 8px; "
            f"padding: 7px 12px; font-weight: 500; }}"
        )
        self._inline_toast.setText(text)
        self._inline_toast.adjustSize()
        self._position_inline_toast()
        self._inline_toast.show()
        self._inline_toast.raise_()
        self._inline_toast_timer.start(max(500, int(duration_ms)))

    def _hide_inline_toast(self):
        if self._inline_toast is not None:
            self._inline_toast.hide()

    def _position_inline_toast(self):
        toast = getattr(self, "_inline_toast", None)
        if toast is None:
            return
        status_h = self.transfer_status.height() if hasattr(self, "transfer_status") else 38
        x = max(16, self.width() - toast.width() - 18)
        y = max(48, self.height() - status_h - toast.height() - 12)
        toast.move(x, y)

    def _paste_urls_from_clipboard(self):
        clipboard = QApplication.clipboard()
        raw = clipboard.text() if clipboard is not None else ""
        if not raw or not raw.strip():
            return
        urls = self._extract_urls_from_text(raw)
        if not urls:
            res = normalize_and_dedupe_urls(raw)
            urls = res.urls
        if urls:
            self._append_urls_to_box(urls, log_prefix="Pasted", raw_count=len([u for u in raw.splitlines() if u.strip()]))
            self._schedule_preview()

    def _copy_log_text(self):
        if not hasattr(self, "log_box"):
            return
        text = self.log_box.toPlainText()
        if not text:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            self.suppress_clipboard_watcher()
            clipboard.setText(text)

    def _open_advanced_drawer(self, tab_index: int | None = None):
        drawer = getattr(self, "advanced_drawer", None)
        if drawer is None:
            return
        if drawer.is_open():
            if tab_index is not None:
                drawer.set_current_tab(tab_index)
            else:
                drawer.close_drawer()
            return
        drawer.open_drawer(tab_index=tab_index)

    def _on_advanced_toggle_changed(self, checked: bool):
        drawer = getattr(self, "advanced_drawer", None)
        if drawer is None:
            return
        if checked:
            if not drawer.is_open():
                drawer.open_drawer()
        else:
            if drawer.is_open():
                drawer.close_drawer()

    def _on_advanced_drawer_opened(self):
        if hasattr(self, "advanced_toggle") and not self.advanced_toggle.isChecked():
            with QSignalBlocker(self.advanced_toggle):
                self.advanced_toggle.setChecked(True)
        if hasattr(self, "storage_deps_widget"):
            self.storage_deps_widget.refresh()

    def _on_advanced_drawer_closed(self):
        if hasattr(self, "advanced_toggle") and self.advanced_toggle.isChecked():
            with QSignalBlocker(self.advanced_toggle):
                self.advanced_toggle.setChecked(False)

    def _count_advanced_overrides(self) -> int:
        count = 0
        ffmpeg_text = self.ffmpeg_path_input.text().strip()
        auto_ffmpeg = getattr(self, "_auto_ffmpeg_path", "") or get_default_ffmpeg_path()
        if ffmpeg_text and (
            not auto_ffmpeg
            or os.path.normcase(os.path.abspath(ffmpeg_text)) != os.path.normcase(os.path.abspath(auto_ffmpeg))
        ):
            count += 1
        if self.cookie_browser_combo.currentText() != "None":
            count += 1
        if self.cookie_file_input.text().strip():
            count += 1
        if self.remember_cookie_path_check.isChecked():
            count += 1
        if self.proxy_input.text().strip():
            count += 1
        if hasattr(self, "max_concurrent_spin") and self.max_concurrent_spin.value() != 3:
            count += 1
        if hasattr(self, "speed_limit_combo") and self._current_speed_limit_kbps() != 0:
            count += 1
        if hasattr(self, "batch_pacing_combo") and normalize_batch_pacing(self.batch_pacing_combo.currentData()) != "auto":
            count += 1
        if self.download_subs_check.isChecked():
            count += 1
        if self.auto_subs_check.isChecked():
            count += 1
        if (self.sub_lang_input.text().strip() or "en.*") != "en.*":
            count += 1
        if not self.embed_metadata_check.isChecked():
            count += 1
        if self.embed_thumb_check.isChecked():
            count += 1
        if self.live_start_check.isChecked():
            count += 1
        if self.format_id_input.text().strip():
            count += 1
        if str(self.duplicate_policy_combo.currentData() or "skip") != "skip":
            count += 1
        if hasattr(self, "shorts_filter_combo") and str(self.shorts_filter_combo.currentData() or "all") != "all":
            count += 1
        if hasattr(self, "sponsorblock_mode_combo") and str(self.sponsorblock_mode_combo.currentData() or "off") != "off":
            count += 1
        if hasattr(self, "embed_chapters_check") and not self.embed_chapters_check.isChecked():
            count += 1
        if hasattr(self, "split_chapters_check") and self.split_chapters_check.isChecked():
            count += 1
        if hasattr(self, "force_reencode_check") and self.force_reencode_check.isChecked():
            count += 1
        if self.video_codec_combo.currentText() != "Auto":
            count += 1
        if self.video_bitrate_input.text().strip():
            count += 1
        if self.resolution_combo.currentText() != "Source":
            count += 1
        if self.frame_rate_combo.currentText() != "Source":
            count += 1
        if self.sample_rate_combo.currentText() != "Source":
            count += 1
        if self.channel_combo.currentText() != "Source":
            count += 1
        if self.compression_combo.currentText() != "Auto":
            count += 1
        if self.start_time_input.text().strip():
            count += 1
        if self.end_time_input.text().strip():
            count += 1
        if self.pattern_input.text().strip():
            count += 1
        if not self.clean_sidecars_check.isChecked():
            count += 1
        return count

    def _update_advanced_override_indicators(self, *_args):
        count = self._count_advanced_overrides()
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_advanced_override_count(count)
        if hasattr(self, "advanced_toggle"):
            base_label = t("home.advanced_btn", "Advanced")
            self.advanced_toggle.setText(f"{base_label} ({count})" if count > 0 else base_label)
        self._refresh_download_plan_pill()

    def _reset_advanced_defaults(self):
        self._restoring_settings = True
        try:
            auto_ffmpeg = getattr(self, "_auto_ffmpeg_path", "") or get_default_ffmpeg_path()
            self.ffmpeg_path_input.setText(auto_ffmpeg)
            self._update_ffmpeg_status_label()
            self.cookie_browser_combo.setCurrentIndex(0)
            self.cookie_file_input.clear()
            self.remember_cookie_path_check.setChecked(False)
            self._invalidate_cookie_consent()
            self.proxy_input.clear()
            if hasattr(self, "max_concurrent_spin"):
                self.max_concurrent_spin.setValue(3)
            if hasattr(self, "speed_limit_combo"):
                self._apply_speed_limit_kbps_to_ui(0)
            if hasattr(self, "batch_pacing_combo"):
                bp_idx = self.batch_pacing_combo.findData("auto")
                self.batch_pacing_combo.setCurrentIndex(bp_idx if bp_idx >= 0 else 0)
            if hasattr(self, "post_queue_action_combo"):
                none_idx = self.post_queue_action_combo.findData("none")
                self.post_queue_action_combo.setCurrentIndex(none_idx if none_idx >= 0 else 0)
            self.download_subs_check.setChecked(False)
            self.auto_subs_check.setChecked(False)
            self.sub_lang_input.setText("en.*")
            self.embed_metadata_check.setChecked(True)
            self.embed_thumb_check.setChecked(False)
            self.live_start_check.setChecked(False)
            self.format_id_input.clear()
            self.duplicate_policy_combo.setCurrentIndex(0)
            if hasattr(self, "shorts_filter_combo"):
                self.shorts_filter_combo.setCurrentIndex(0)
            if hasattr(self, "sponsorblock_mode_combo"):
                self.sponsorblock_mode_combo.setCurrentIndex(0)
            for cat_key, cb in getattr(self, "sponsorblock_category_checks", {}).items():
                cb.setChecked(cat_key in DEFAULT_SPONSORBLOCK_CATEGORIES)
            self._sync_sponsorblock_categories_enabled()
            self.video_codec_combo.setCurrentIndex(0)
            self.video_bitrate_input.clear()
            self.resolution_combo.setCurrentIndex(0)
            self.frame_rate_combo.setCurrentIndex(0)
            self.sample_rate_combo.setCurrentIndex(0)
            self.channel_combo.setCurrentIndex(0)
            self.compression_combo.setCurrentIndex(0)
            self.start_time_input.clear()
            self.end_time_input.clear()
            self.pattern_input.clear()
            with QSignalBlocker(self.pattern_preset_combo):
                self.pattern_preset_combo.setCurrentIndex(0)
            if hasattr(self, "embed_chapters_check"):
                self.embed_chapters_check.setChecked(True)
            if hasattr(self, "split_chapters_check"):
                self.split_chapters_check.setChecked(False)
            if hasattr(self, "force_reencode_check"):
                self.force_reencode_check.setChecked(False)
            self.clean_sidecars_check.setChecked(True)
        finally:
            self._restoring_settings = False
        if getattr(self, "_active_preset_id", ""):
            self._active_preset_id = ""
            self._config["active_preset_id"] = ""
            self._sync_preset_combo_selection()
        self._update_advanced_override_indicators()
        if self._persist_settings:
            self._save_settings()

    def _current_speed_limit_kbps(self) -> int:
        combo = getattr(self, "speed_limit_combo", None)
        if combo is None:
            return 0
        data = combo.currentData()
        if data == "custom":
            spin = getattr(self, "speed_limit_custom_spin", None)
            return max(1, int(spin.value())) if spin is not None else 512
        if isinstance(data, bool):
            return 0
        try:
            return max(0, int(data or 0))
        except (TypeError, ValueError):
            return 0

    def _apply_speed_limit_kbps_to_ui(self, raw_kbps) -> None:
        combo = getattr(self, "speed_limit_combo", None)
        spin = getattr(self, "speed_limit_custom_spin", None)
        if combo is None:
            return
        if isinstance(raw_kbps, bool):
            kbps = 0
        else:
            try:
                kbps = max(0, int(raw_kbps or 0))
            except (TypeError, ValueError):
                kbps = 0

        preset_idx = combo.findData(kbps)
        with QSignalBlocker(combo):
            if preset_idx >= 0:
                combo.setCurrentIndex(preset_idx)
            else:
                custom_idx = combo.findData("custom")
                combo.setCurrentIndex(custom_idx if custom_idx >= 0 else 0)
        is_custom = combo.currentData() == "custom"
        if spin is not None:
            if is_custom and kbps > 0:
                with QSignalBlocker(spin):
                    spin.setValue(kbps)
            spin.setVisible(is_custom)

    def _on_speed_limit_combo_changed(self, _index: int = 0) -> None:
        combo = getattr(self, "speed_limit_combo", None)
        spin = getattr(self, "speed_limit_custom_spin", None)
        if combo is not None and spin is not None:
            spin.setVisible(combo.currentData() == "custom")
        self._update_advanced_override_indicators()

    def _on_batch_pacing_changed(self, _index: int = 0) -> None:
        combo = getattr(self, "batch_pacing_combo", None)
        if combo is None:
            return
        mode = normalize_batch_pacing(combo.currentData())
        if not getattr(self, "_restoring_settings", False):
            self._config["batch_pacing"] = mode
            if self._persist_settings:
                self._save_settings()
        self._update_advanced_override_indicators()

    def _on_post_queue_action_changed(self, _index: int = 0) -> None:
        if getattr(self, "_restoring_settings", False):
            return
        combo = getattr(self, "post_queue_action_combo", None)
        if combo is None:
            return
        action = normalize_post_queue_action(str(combo.currentData() or "none"))
        self._config["post_queue_action"] = action
        if self._persist_settings:
            self._save_settings()

    # ------------------------------------------------------------------
    # Smart / Creator / Custom Presets & Download Plan Pill
    # ------------------------------------------------------------------

    def _custom_presets_list(self) -> list[dict]:
        cleaned = sanitize_custom_presets(self._config.get("custom_presets", []))
        self._config["custom_presets"] = cleaned
        return cleaned

    def _add_preset_group_header(self, label: str) -> None:
        combo = self.preset_combo
        idx = combo.count()
        combo.addItem(label, f"header:{label}")
        model = combo.model()
        item = model.item(idx) if hasattr(model, "item") else None
        if item is not None:
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            font = item.font()
            font.setBold(True)
            item.setFont(font)

    def _rebuild_preset_combo(self) -> None:
        combo = getattr(self, "preset_combo", None)
        if combo is None:
            return
        custom_dicts = self._custom_presets_list()
        all_presets = list_all_presets(custom_dicts)
        custom_presets = [p for p in all_presets if p.category == "custom"]

        active_id = str(getattr(self, "_active_preset_id", "") or "").strip()
        if active_id and get_preset_by_id(active_id, custom_dicts) is None:
            active_id = ""
            self._active_preset_id = ""

        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem(t("presets.none_selected", "Custom / Manual"), "none:")

            combo.insertSeparator(combo.count())
            self._add_preset_group_header(t("presets.group_smart", "Smart Presets"))
            for preset in SMART_PRESETS:
                idx = combo.count()
                combo.addItem(preset.name, f"preset:{preset.preset_id}")
                if preset.notes:
                    combo.setItemData(idx, preset.notes, Qt.ItemDataRole.ToolTipRole)

            combo.insertSeparator(combo.count())
            self._add_preset_group_header(t("presets.group_creator", "Creator Presets"))
            for preset in CREATOR_PRESETS:
                idx = combo.count()
                combo.addItem(preset.name, f"preset:{preset.preset_id}")
                if preset.notes:
                    combo.setItemData(idx, preset.notes, Qt.ItemDataRole.ToolTipRole)

            combo.insertSeparator(combo.count())
            self._add_preset_group_header(t("presets.group_custom", "Custom Profiles"))
            if custom_presets:
                for preset in custom_presets:
                    idx = combo.count()
                    combo.addItem(preset.name, f"preset:{preset.preset_id}")
                    if preset.notes:
                        combo.setItemData(idx, preset.notes, Qt.ItemDataRole.ToolTipRole)
            else:
                empty_idx = combo.count()
                combo.addItem(t("presets.no_custom", "No custom profiles"), "empty:")
                model = combo.model()
                item = model.item(empty_idx) if hasattr(model, "item") else None
                if item is not None:
                    item.setFlags(Qt.ItemFlag.NoItemFlags)

            combo.insertSeparator(combo.count())
            combo.addItem(t("presets.save_current", "Save Current as Preset..."), "action:save_custom")
            del_idx = combo.count()
            combo.addItem(
                t("presets.delete_active", "Delete Active Custom Preset..."),
                "action:delete_custom",
            )
            self._update_delete_preset_item_enabled(del_idx)
            self._select_preset_combo_by_id(active_id)

    def _update_delete_preset_item_enabled(self, del_idx: int | None = None) -> None:
        combo = getattr(self, "preset_combo", None)
        if combo is None:
            return
        if del_idx is None:
            del_idx = combo.findData("action:delete_custom")
        if del_idx < 0:
            return
        active_id = str(getattr(self, "_active_preset_id", "") or "").strip()
        can_delete = bool(
            active_id
            and not is_builtin_preset_id(active_id)
            and get_preset_by_id(active_id, self._custom_presets_list()) is not None
        )
        model = combo.model()
        item = model.item(del_idx) if hasattr(model, "item") else None
        if item is not None:
            item.setEnabled(can_delete)

    def _select_preset_combo_by_id(self, preset_id: str) -> None:
        combo = getattr(self, "preset_combo", None)
        if combo is None:
            return
        target = f"preset:{preset_id}" if preset_id else "none:"
        idx = combo.findData(target)
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._update_delete_preset_item_enabled()

    def _sync_preset_combo_selection(self) -> None:
        combo = getattr(self, "preset_combo", None)
        if combo is None:
            return
        with QSignalBlocker(combo):
            self._select_preset_combo_by_id(str(getattr(self, "_active_preset_id", "") or "").strip())

    def _on_manual_option_changed(self, *_args) -> None:
        if not getattr(self, "_applying_preset", False) and not getattr(self, "_restoring_settings", False):
            if getattr(self, "_active_preset_id", ""):
                self._active_preset_id = ""
                self._config["active_preset_id"] = ""
                self._sync_preset_combo_selection()
                if self._persist_settings:
                    self._save_settings()
        self._update_options_summary()
        self._refresh_download_plan_pill()

    def _on_preset_combo_changed(self, index: int) -> None:
        combo = getattr(self, "preset_combo", None)
        if combo is None or index < 0:
            return
        raw = str(combo.itemData(index) or "")
        if ":" not in raw:
            return
        kind, value = raw.split(":", 1)
        if kind == "none":
            self._active_preset_id = ""
            self._config["active_preset_id"] = ""
            self._update_delete_preset_item_enabled()
            self._refresh_download_plan_pill()
            if self._persist_settings:
                self._save_settings()
            return
        if kind == "preset":
            self.apply_preset(value)
            return
        if kind == "action":
            self._sync_preset_combo_selection()
            if value == "save_custom":
                self._prompt_save_custom_preset()
            elif value == "delete_custom":
                self._prompt_delete_active_custom_preset()

    def apply_preset(self, preset_id: str) -> bool:
        """Apply a built-in or custom preset by ID to the UI and persist selection."""
        custom_dicts = self._custom_presets_list()
        preset = get_preset_by_id(preset_id, custom_dicts)
        if preset is None:
            return False

        updated = apply_preset_to_settings(preset, self._settings_from_ui())
        self._applying_preset = True
        try:
            is_audio = updated.get("format", "video") == "audio"
            with QSignalBlocker(self.video_radio), QSignalBlocker(self.audio_radio):
                if is_audio:
                    self.audio_radio.setChecked(True)
                else:
                    self.video_radio.setChecked(True)
            self._sync_format_controls(not is_audio)
            with QSignalBlocker(self.quality_combo):
                self._set_combo_value(self.quality_combo, updated.get("quality"))
            with QSignalBlocker(self.output_format_combo):
                self._set_combo_value(self.output_format_combo, updated.get("output_format"))

            self._set_combo_value(self.video_codec_combo, updated.get("video_codec"))
            self.video_bitrate_input.setText(updated.get("video_bitrate", ""))
            self._set_combo_value(self.resolution_combo, updated.get("conversion_resolution"))
            self._set_combo_value(self.frame_rate_combo, updated.get("frame_rate"))
            self._set_combo_value(self.sample_rate_combo, updated.get("sample_rate"))
            self._set_combo_value(self.channel_combo, updated.get("channels"))
            self._set_combo_value(self.compression_combo, updated.get("compression_level"))
            self.embed_metadata_check.setChecked(bool(updated.get("embed_metadata", True)))
            self.embed_thumb_check.setChecked(bool(updated.get("embed_thumbnail", False)))
            self.embed_chapters_check.setChecked(bool(updated.get("embed_chapters", True)))
            if hasattr(self, "force_reencode_check"):
                self.force_reencode_check.setChecked(bool(updated.get("force_reencode", False)))
            self.format_id_input.setText("")

            self._active_preset_id = preset.preset_id
            self._config["active_preset_id"] = preset.preset_id
            self._sync_preset_combo_selection()
        finally:
            self._applying_preset = False

        self._update_advanced_override_indicators()
        if self._persist_settings:
            self._save_settings()
        self._show_inline_toast(
            t("presets.applied_toast", "Preset applied: {name}", name=preset.name)
        )
        return True

    def _prompt_save_custom_preset(self) -> bool:
        name, ok = QInputDialog.getText(
            self,
            t("presets.save_dialog_title", "Save Custom Preset"),
            t("presets.save_dialog_prompt", "Enter a name for this custom profile:"),
        )
        clean_name = str(name or "").strip()
        if not ok or not clean_name:
            return False
        preset = build_preset_from_settings(clean_name, self._settings_from_ui())
        self._config["custom_presets"] = save_custom_preset(self._custom_presets_list(), preset)
        self._active_preset_id = preset.preset_id
        self._config["active_preset_id"] = preset.preset_id
        self._rebuild_preset_combo()
        self._refresh_download_plan_pill()
        if self._persist_settings:
            self._save_settings()
        self._show_inline_toast(
            t("presets.saved_toast", "Saved custom preset: {name}", name=preset.name)
        )
        return True

    def _prompt_delete_active_custom_preset(self) -> bool:
        active_id = str(getattr(self, "_active_preset_id", "") or "").strip()
        custom_dicts = self._custom_presets_list()
        if not active_id or is_builtin_preset_id(active_id):
            return False
        preset = get_preset_by_id(active_id, custom_dicts)
        if preset is None:
            return False
        answer = QMessageBox.question(
            self,
            t("presets.delete_dialog_title", "Delete Custom Preset"),
            t(
                "presets.delete_dialog_confirm",
                "Delete custom preset '{name}'?",
                name=preset.name,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        self._config["custom_presets"] = delete_custom_preset(custom_dicts, active_id)
        self._active_preset_id = ""
        self._config["active_preset_id"] = ""
        self._rebuild_preset_combo()
        self._refresh_download_plan_pill()
        if self._persist_settings:
            self._save_settings()
        self._show_inline_toast(
            t("presets.deleted_toast", "Deleted custom preset: {name}", name=preset.name)
        )
        return True

    def _current_preview_meta(self) -> dict | None:
        preview = getattr(self, "_current_preview_data", None)
        meta = dict(preview) if isinstance(preview, dict) else {}
        first_url = self._first_url() if hasattr(self, "_first_url") else ""
        if first_url and not meta.get("webpage_url") and not meta.get("url"):
            meta["webpage_url"] = first_url
        return meta or None

    def _update_options_summary(self) -> None:
        lbl = getattr(self, "options_summary_lbl", None)
        if lbl is None:
            return
        quality = self.quality_combo.currentText().strip() if hasattr(self, "quality_combo") else ""
        fmt = self.output_format_combo.currentText().strip() if hasattr(self, "output_format_combo") else ""
        summary = " · ".join(part for part in (quality, fmt) if part)
        lbl.setText(summary)

    def _refresh_download_plan_pill(self, *_args) -> None:
        self._update_options_summary()
        pill = getattr(self, "plan_pill_btn", None)
        if pill is None:
            return
        from ...core.plan_preview import build_download_plan

        plan = build_download_plan(
            self._settings_from_ui(),
            preview_meta=self._current_preview_meta(),
        )
        is_remux = plan.execution_mode == "instant_remux"
        pill.setText(
            t("plan.pill_instant_remux", "Instant Remux")
            if is_remux
            else t("plan.pill_reencode", "Re-Encode")
        )
        if pill.property("planMode") != plan.execution_mode:
            pill.setProperty("planMode", plan.execution_mode)
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        hint = t("plan.pill_tooltip_hint", "Click to inspect Download Plan & yt-dlp CLI command")
        pill.setToolTip(f"{plan.format_summary}\n{plan.reason}\n\n{hint}")

    def _show_download_plan_dialog(self) -> None:
        dlg = DownloadPlanDialog(
            self._settings_from_ui(include_cookie_file=True),
            preview_meta=self._current_preview_meta(),
            parent=self,
        )
        dlg.exec()

    # ------------------------------------------------------------------
    # Command Palette (Ctrl+K) & Interactive Playlist Picker
    # ------------------------------------------------------------------

    @staticmethod
    def _is_playlist_url(url: str) -> bool:
        raw = str(url or "").strip()
        if not raw:
            return False
        try:
            parsed = urllib.parse.urlsplit(raw)
        except ValueError:
            return False
        query = urllib.parse.parse_qs(parsed.query)
        if query.get("list"):
            return True
        path_low = (parsed.path or "").lower()
        return any(
            token in path_low
            for token in ("/playlist", "/sets/", "/album/", "/channel/", "/videos", "/streams")
        )

    def _sync_pick_playlist_button(self, preview: dict | None = None) -> None:
        btn = getattr(self, "pick_playlist_btn", None)
        if btn is None:
            return
        cur_url = self._current_preview_url() if hasattr(self, "_current_preview_url") else ""
        is_pl = bool(
            isinstance(preview, dict)
            and (
                preview.get("is_playlist")
                or preview.get("_type") == "playlist"
                or int(preview.get("playlist_count") or 0) > 1
            )
        ) or self._is_playlist_url(cur_url)
        btn.setVisible(is_pl)
        btn.setEnabled(is_pl)

    def _open_playlist_picker(
        self,
        url: str | None = None,
        *,
        entries: list[dict] | None = None,
        fetcher=None,
    ) -> bool:
        target_url = str(url or self._current_preview_url() or self._first_url() or "").strip()
        if not target_url and entries is None:
            self._show_inline_toast(
                t("picker.no_url_toast", "Paste a playlist URL first to pick items")
            )
            return False

        current_settings = self._settings_from_ui(include_cookie_file=True)
        dlg = PlaylistPickerDialog(
            target_url,
            settings=current_settings,
            entries=entries,
            fetcher=fetcher,
            playlist_end=500,
            shorts_mode=current_settings.get("shorts_filter", "all"),
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False

        selected_urls = dlg.selected_urls()
        if selected_urls:
            self._append_urls_to_box(selected_urls, log_prefix="Playlist Picker")
            self._schedule_preview()
        return True

    def _paste_and_start_queue(self) -> None:
        self._paste_urls_from_clipboard()
        if not self._first_url():
            return
        self.set_active_page(0)
        if not self._is_downloading():
            self._start_download()

    def _setup_command_palette_shortcuts(self) -> None:
        target_p = QKeySequence("Ctrl+P").toString(QKeySequence.SequenceFormat.PortableText)
        bound_sequences: set[str] = set()
        for act in self.findChildren(QAction):
            for seq in act.shortcuts():
                text = seq.toString(QKeySequence.SequenceFormat.PortableText)
                if text:
                    bound_sequences.add(text)
        for sc in self.findChildren(QShortcut):
            text = sc.key().toString(QKeySequence.SequenceFormat.PortableText)
            if text:
                bound_sequences.add(text)
        if target_p and target_p not in bound_sequences:
            self._command_palette_fallback_shortcut = QShortcut(QKeySequence("Ctrl+P"), self)
            self._command_palette_fallback_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            self._command_palette_fallback_shortcut.activated.connect(self._show_command_palette)

    def _build_command_palette_items(self) -> list[CommandItem]:
        items: list[CommandItem] = []

        # Smart, Creator, and Custom Presets
        for preset in list_all_presets(self._custom_presets_list()):
            items.append(
                CommandItem(
                    command_id=f"preset:{preset.preset_id}",
                    title=f"Preset: {preset.name}",
                    category="Preset",
                    keywords=(preset.category, preset.mode, preset.container, preset.notes),
                    payload=preset.preset_id,
                )
            )

        # Core Actions
        conv_rec = self.plugin_host.get_record("ameba.converter") if hasattr(self, "plugin_host") else None
        converter_enabled = True if conv_rec is None else bool(conv_rec.enabled)

        core_actions = [
            CommandItem(
                command_id="action:paste_and_start",
                title="Paste & Start Queue",
                category="Action",
                keywords=("clipboard", "download", "start", "queue", "paste"),
            ),
        ]
        if converter_enabled:
            core_actions.append(
                CommandItem(
                    command_id="action:open_converter",
                    title="Open Universal Converter",
                    category="Action",
                    keywords=("converter", "convert", "ffmpeg", "pillow", "format", "transcode"),
                )
            )
        core_actions.extend([
            CommandItem(
                command_id="action:open_download_plan",
                title="Open Download Plan / CLI",
                category="Action",
                keywords=("plan", "cli", "yt-dlp", "command", "remux", "transcode"),
            ),
            CommandItem(
                command_id="action:open_advanced",
                title="Open Advanced Options",
                category="Action",
                keywords=("drawer", "settings", "cookies", "proxy", "ffmpeg", "shorts"),
            ),
            CommandItem(
                command_id="action:pick_playlist",
                title="Pick Playlist Items...",
                category="Action",
                keywords=("playlist", "picker", "items", "shorts", "select", "range"),
            ),
            CommandItem(
                command_id="action:open_save_folder",
                title="Open Save Folder",
                category="Action",
                keywords=("folder", "output", "directory", "explorer"),
            ),
            CommandItem(
                command_id="action:retry_failed",
                title="Retry Failed",
                category="Action",
                keywords=("retry", "failed", "queue", "error"),
            ),
            CommandItem(
                command_id="action:clear_queue",
                title="Clear Queue",
                category="Action",
                keywords=("clear", "reset", "queue"),
            ),
            CommandItem(
                command_id="action:check_updates",
                title="Check for Updates",
                category="Action",
                keywords=("update", "yt-dlp", "ffmpeg", "version"),
            ),
        ])
        items.extend(core_actions)

        # View & Toggles
        items.extend([
            CommandItem(
                command_id="view:toggle_sidebar",
                title="Toggle Compact Sidebar",
                category="View",
                keywords=("sidebar", "navigation", "rail", "compact"),
            ),
            CommandItem(
                command_id="view:toggle_developer_mode",
                title="Toggle Developer Mode",
                category="View",
                keywords=("developer", "mailpit", "debug", "inbox"),
            ),
            CommandItem(
                command_id="view:toggle_clipboard_watcher",
                title="Toggle Smart Clipboard Watcher",
                category="View",
                keywords=("clipboard", "watcher", "monitor", "auto"),
            ),
        ])

        # All Theme Presets
        for theme_label in THEME_PRESETS:
            items.append(
                CommandItem(
                    command_id=f"theme:{theme_label}",
                    title=f"Switch Theme: {theme_label}",
                    category="Theme",
                    keywords=("theme", "color", "appearance", theme_label.lower()),
                    payload=theme_label,
                )
            )

        # Active Plugin Commands (dynamic Ctrl+K merge)
        self._plugin_command_map = {}
        if hasattr(self, "plugin_host") and self.plugin_host is not None:
            plugin_cat = t("palette.category_plugin", "Plugin")
            for entry in self.plugin_host.list_active_commands():
                cmd_id = f"plugin:{entry.plugin_id}:{entry.id}"
                self._plugin_command_map[cmd_id] = entry
                manifest = self.plugin_host.get_manifest(entry.plugin_id)
                plugin_name = _localized_plugin_title(manifest) if manifest is not None else entry.plugin_id
                keywords = tuple(
                    k for k in (entry.plugin_id, plugin_name, entry.id, entry.subtitle) if k
                )
                items.append(
                    CommandItem(
                        command_id=cmd_id,
                        title=entry.title,
                        category=plugin_cat,
                        keywords=keywords,
                        shortcut=entry.shortcut or "",
                        payload=entry.plugin_id,
                    )
                )

        return items

    def _execute_command_palette_item(self, cmd: CommandItem) -> None:
        if cmd is None:
            return
        cid = cmd.command_id
        if cid.startswith("plugin:"):
            entry: CommandEntry | None = None
            if hasattr(self, "plugin_host") and self.plugin_host is not None:
                for active_entry in self.plugin_host.list_active_commands():
                    if f"plugin:{active_entry.plugin_id}:{active_entry.id}" == cid:
                        if self.plugin_host.is_active(active_entry.plugin_id):
                            entry = active_entry
                        break
            if entry is not None and callable(entry.callback):
                try:
                    entry.callback()
                except Exception as exc:
                    logger.warning("Plugin command '%s' failed: %s", cid, exc)
            return
        if cid.startswith("preset:"):
            preset_id = cmd.payload or cid.split(":", 1)[1]
            self.apply_preset(preset_id)
            return
        if cid.startswith("theme:"):
            theme_label = cmd.payload or cid.split(":", 1)[1]
            self._on_title_theme_selected(theme_label)
            return

        dispatch = {
            "action:paste_and_start": self._paste_and_start_queue,
            "action:open_converter": lambda: self.set_active_page(3),
            "action:open_download_plan": self._show_download_plan_dialog,
            "action:open_advanced": lambda: self._open_advanced_drawer(),
            "action:pick_playlist": lambda: self._open_playlist_picker(),
            "action:open_save_folder": self._open_output_folder,
            "action:retry_failed": self._retry_failed_from_queue,
            "action:clear_queue": self._clear_queue_view,
            "action:check_updates": self._show_updates_dialog,
            "view:toggle_sidebar": self._toggle_sidebar,
            "view:toggle_developer_mode": (
                lambda: self.developer_mode_act.trigger()
                if hasattr(self, "developer_mode_act")
                else self._on_developer_mode_toggled(not self._is_developer_mode_enabled())
            ),
            "view:toggle_clipboard_watcher": (
                lambda: self.clipboard_watcher_act.trigger()
                if hasattr(self, "clipboard_watcher_act")
                else self._on_clipboard_watcher_toggled(not self._is_clipboard_watcher_enabled())
            ),
        }
        handler = dispatch.get(cid)
        if callable(handler):
            handler()

    def _show_command_palette(self) -> None:
        from .command_palette import CommandPalette

        dlg = CommandPalette(
            self._build_command_palette_items(),
            on_execute=self._execute_command_palette_item,
            parent=self,
        )
        self._active_command_palette = dlg
        try:
            dlg.exec()
        finally:
            if getattr(self, "_active_command_palette", None) is dlg:
                self._active_command_palette = None

    def _on_title_theme_selected(self, name: str):
        if name in THEME_PRESETS:
            self._config["theme_name"] = name
            self._config["theme_colors"] = deepcopy(THEME_PRESETS[name])
            self._apply_ui_theme()
            if self._persist_settings:
                self._save_settings()
        elif name == "Custom":
            self._show_theme_dialog()

    def _target_preview_size(self) -> QSize:
        if self.width() >= 1600:
            return QSize(LARGE_PREVIEW_WIDTH, LARGE_PREVIEW_HEIGHT)
        return QSize(COMPACT_PREVIEW_WIDTH, COMPACT_PREVIEW_HEIGHT)

    def _sync_preview_image_size(self) -> None:
        lbl = getattr(self, "preview_image", None)
        if lbl is None:
            return
        target = self._target_preview_size()
        if lbl.size() == target:
            return
        lbl.setFixedSize(target)
        if getattr(self, "_showing_preview_placeholder", False):
            self._show_preview_placeholder()
        else:
            cached_pm = getattr(self, "_current_preview_pixmap", None)
            if cached_pm is not None and not cached_pm.isNull():
                lbl.setPixmap(
                    cached_pm.scaled(
                        target,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )

    def _update_preview_spec_chips(self, preview: dict | None) -> None:
        host = getattr(self, "_preview_chips_host", None)
        layout = getattr(self, "_preview_chips_layout", None)
        if host is None or layout is None:
            return
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not isinstance(preview, dict) or not preview:
            host.setVisible(False)
            return

        chips: list[str] = []
        raw_specs = preview.get("specs")
        if isinstance(raw_specs, (list, tuple)):
            for spec in raw_specs:
                text = str(spec or "").strip()
                if text and text not in chips:
                    chips.append(text)
        if preview.get("is_playlist") or preview.get("_type") == "playlist":
            p_count = int(preview.get("playlist_count") or 0)
            chips.append(f"Playlist ({p_count})" if p_count > 0 else "Playlist")
        res = str(preview.get("resolution") or "").strip()
        if not res and preview.get("height"):
            try:
                h = int(preview["height"])
                if h > 0:
                    res = f"{h}p"
            except (TypeError, ValueError):
                pass
        if res and res not in chips:
            chips.append(res)
        abr = preview.get("abr") or preview.get("source_abr")
        if abr:
            try:
                abr_val = int(round(float(abr)))
                if abr_val > 0:
                    abr_chip = f"{abr_val} kbps"
                    if abr_chip not in chips:
                        chips.append(abr_chip)
            except (TypeError, ValueError):
                pass
        ext = str(preview.get("ext") or preview.get("source_ext") or "").strip().upper().lstrip(".")
        if ext and ext not in chips:
            chips.append(ext)
        vcodec = str(preview.get("vcodec") or "").strip()
        if vcodec and vcodec.lower() != "none":
            short_vc = vcodec.split(".", 1)[0].upper()
            if short_vc not in chips:
                chips.append(short_vc)

        if not chips:
            host.setVisible(False)
            return
        for text in chips[:4]:
            chip = QLabel(text)
            chip.setObjectName("PreviewSpecChip")
            chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            layout.addWidget(chip)
        layout.addStretch(1)
        host.setVisible(True)

    def _show_preview_placeholder(self, theme=None):
        self._showing_preview_placeholder = True
        self._current_preview_pixmap = None
        if not hasattr(self, "preview_image"):
            return
        resolved_theme = self._active_theme_colors(theme)
        target = self._target_preview_size()
        self.preview_image.setPixmap(
            media_placeholder_pixmap(target.width(), target.height(), theme=resolved_theme)
        )
        self.preview_image.setText("")

    def _refresh_themed_icons(self, theme=None):
        """Refresh window, button, tab, radio, and menu icons for the active theme."""
        base_theme = normalize_theme(self._config.get("theme_colors") if theme is None else theme)
        resolved_theme = (
            build_incognito_theme(base_theme)
            if (theme is None and self._is_private_mode())
            else base_theme
        )
        tokens = theme_palette_tokens(resolved_theme)

        win_icon = app_window_icon(resolved_theme)
        if not win_icon.isNull():
            self.setWindowIcon(win_icon)
            app = QApplication.instance()
            if app is not None:
                app.setWindowIcon(win_icon)

        if hasattr(self, "title_bar"):
            self.title_bar.refresh_theme(resolved_theme)
        if hasattr(self, "update_banner") and hasattr(self.update_banner, "refresh_theme"):
            self.update_banner.refresh_theme(resolved_theme)
        if hasattr(self, "nav_rail"):
            self.nav_rail.refresh_theme(resolved_theme)
        if hasattr(self, "advanced_drawer"):
            self.advanced_drawer.refresh_theme(resolved_theme)
        if hasattr(self, "queue_restore_banner"):
            self.queue_restore_banner.refresh_theme(resolved_theme)
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.refresh_theme(resolved_theme)
        if hasattr(self, "transfer_status") and hasattr(self.transfer_status, "refresh_theme"):
            self.transfer_status.refresh_theme(resolved_theme)
        if hasattr(self, "storage_deps_widget"):
            self.storage_deps_widget.refresh_theme(resolved_theme)
        current_idx = self.page_stack.currentIndex() if hasattr(self, "page_stack") else 0
        for page_idx, page_widget in self._mounted_lazy_pages():
            if page_widget is None:
                continue
            if page_idx == current_idx:
                if hasattr(page_widget, "refresh_theme"):
                    page_widget.refresh_theme(resolved_theme)
                self._dirty_theme_pages.discard(page_idx)
            else:
                self._dirty_theme_pages.add(page_idx)
        self._refresh_private_mode_theme(resolved_theme)

        seg_qss = (
            f"background: {tokens['surface_2']}; border: 1px solid {tokens['border']}; border-radius: 8px;"
        )
        mode_frame = getattr(self, "_mode_switch_frame", None)
        if mode_frame is not None:
            set_stylesheet_if_changed(mode_frame, f"QFrame#{mode_frame.objectName()} {{ {seg_qss} }}")

        retry_has_failed = (
            hasattr(self, "queue_retry_btn")
            and self.queue_retry_btn.property("hasFailed") == "true"
        )
        retry_icon_color = tokens["warn_fg"] if retry_has_failed else tokens["text"]

        button_specs = (
            ("download_button", "download", tokens["accent_text"]),
            ("pause_resume_button", "download" if getattr(self, "_queue_paused", False) else "pause", tokens["text"]),
            ("cancel_button", "cancel", tokens["text"]),
            ("open_folder_button", "folder", tokens["text"]),
            ("browse_button", "folder", tokens["text"]),
            ("paste_urls_btn", "paste", tokens["text"]),
            ("clear_urls_btn", "trash", tokens["text"]),
            ("ffmpeg_browse_btn", "folder", tokens["text"]),
            ("cookie_browse_btn", "folder", tokens["text"]),
            ("pick_playlist_btn", "library", tokens["text"]),
            ("download_thumbnail_btn", "image", tokens["text"]),
            ("advanced_toggle", "settings", tokens["text"]),
            ("open_plan_cli_btn", "preview", tokens["text"]),
            ("copy_log_btn", "copy", tokens["text"]),
            ("clear_log_btn", "trash", tokens["text"]),
            ("queue_clear_btn", "trash", tokens["text"]),
            ("queue_recovery_btn", "alert", tokens["text"]),
            ("queue_retry_btn", "history", retry_icon_color),
            ("check_library_btn", "update", tokens["text"]),
            ("list_formats_btn", "video", tokens["text"]),
        )
        for attr_name, icon_name, icon_color in button_specs:
            widget = getattr(self, attr_name, None)
            if widget is not None:
                if attr_name in ("queue_clear_btn", "queue_recovery_btn", "queue_retry_btn"):
                    icon_size = 13
                elif attr_name == "advanced_toggle":
                    icon_size = 15
                else:
                    icon_size = 18
                widget.setIcon(themed_icon(icon_name, theme=resolved_theme, color=icon_color, size=icon_size))

        self._update_batch_nav_icons(resolved_theme)

        if hasattr(self, "main_tab_widget"):
            tab_icons = ("download", "account", "mail", "convert", "images", "plus")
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
            ("import_bookmarks_act", "globe", tokens["text"]),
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
            ("open_advanced_act", "settings", tokens["text"]),
            ("download_plan_act", "preview", tokens["text"]),
            ("command_palette_act", "preview", tokens["text"]),
            ("library_act", "library", tokens["text"]),
            ("inspect_act", "preview", tokens["text"]),
            ("zoom_in_act", "zoom_in", tokens["text"]),
            ("zoom_out_act", "zoom_out", tokens["text"]),
            ("zoom_reset_act", "zoom_reset", tokens["text"]),
            ("help_center_act", "help", tokens["text"]),
            ("platforms_act", "globe", tokens["text"]),
            ("updates_act", "update", tokens["text"]),
            ("about_act", "settings", tokens["text"]),
            ("uninstall_act", "trash", tokens["danger"]),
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

    def refresh_theme(self, theme=None) -> None:
        """Refresh window icons and visible child widgets without re-entering apply_theme."""
        base_theme = normalize_theme(self._config.get("theme_colors") if theme is None else theme)
        resolved = (
            build_incognito_theme(base_theme)
            if (theme is None and self._is_private_mode())
            else base_theme
        )
        self._refresh_themed_icons(resolved)
        if hasattr(self, "title_bar"):
            self.title_bar.set_current_theme_name(
                theme_name(normalize_theme(self._config.get("theme_colors")))
            )
        if getattr(self, "_showing_preview_placeholder", False) and hasattr(self, "preview_image"):
            target = self._target_preview_size()
            self.preview_image.setFixedSize(target)
            self.preview_image.setPixmap(
                media_placeholder_pixmap(target.width(), target.height(), theme=resolved)
            )
            self.preview_image.setText("")
        self._refresh_tray_appearance(resolved)
        if hasattr(self, "clipboard_watcher"):
            self.clipboard_watcher.refresh_theme(resolved)
        if hasattr(self, "ffmpeg_status_label"):
            self._update_ffmpeg_status_label()
        self._refresh_queue_status_colors()

    def _apply_ui_theme(self):
        """Apply the saved colors and one proportional font scale to all Qt widgets."""
        app = QApplication.instance()
        if not app:
            return
        scaled_size = self._scaled_font_size()
        base_theme = normalize_theme(self._config.get("theme_colors"))
        theme = build_incognito_theme(base_theme) if self._is_private_mode() else base_theme
        was_updates_enabled = self.updatesEnabled()
        if was_updates_enabled:
            self.setUpdatesEnabled(False)
        try:
            apply_theme(
                app,
                theme,
                base_font_size=scaled_size,
                ui_family=self.font_family,
                _skip_refresh_widgets=(self,),
            )
            app_font = app.font()
            if self.font().family() != app_font.family() or self.font().pointSize() != app_font.pointSize():
                self.setFont(app_font)
            self.refresh_theme(theme)
        finally:
            if was_updates_enabled:
                self.setUpdatesEnabled(True)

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
        if action in ("copy", "cut"):
            self.suppress_clipboard_watcher()
        if hasattr(widget, action):
            getattr(widget, action)()
        elif action == "select_all" and hasattr(widget, "selectAll"):
            widget.selectAll()

    def _new_link_list(self):
        current = self.page_stack.currentWidget() if hasattr(self, "page_stack") else None
        if self._images_widget is not None and current is self._images_widget:
            self._images_widget.clear_workspace()
        elif self._converter_widget is not None and current is self._converter_widget:
            self._converter_widget.clear_workspace()
        else:
            if hasattr(self, "_preview_timer"):
                self._preview_timer.stop()
            self._preview_token += 1
            self._pending_preview_url = ""
            self._batch_urls = []
            self._batch_previews = {}
            self._current_batch_idx = 0
            if hasattr(self, "url_text"):
                with QSignalBlocker(self.url_text):
                    self.url_text.clear()
                self.url_text.setFocus()
            self._update_batch_navigation()
            self._clear_preview()
            self._failed_this_run = []
            self._failed_by_url = {}
            self._pending_error_alerts.clear()
            self._suppressed_error_alerts = 0
            self._error_overflow_notified = False
            if hasattr(self, "recovery_banner"):
                self.recovery_banner.hide()
            if hasattr(self, "queue_recovery_btn"):
                self.queue_recovery_btn.setEnabled(False)
            self._clear_queue_view()
            self._clear_buffered_log()

        if hasattr(self, "transfer_status"):
            cleared_msg = t("home.workspace_cleared", "Workspace cleared")
            if not self._is_downloading():
                self.transfer_status.set_transfer_state(cleared_msg, progress=0)
            else:
                self.transfer_status._last_status = cleared_msg
                self.transfer_status.status_label.setText(cleared_msg)
            QTimer.singleShot(2500, self, self._restore_ready_after_workspace_clear)

    def _restore_ready_after_workspace_clear(self) -> None:
        if not _is_qt_valid(self) or not hasattr(self, "transfer_status") or not _is_qt_valid(self.transfer_status) or self._is_downloading():
            return
        cleared_msg = t("home.workspace_cleared", "Workspace cleared")
        if self.transfer_status.status_label.text() == cleared_msg:
            self.transfer_status._last_status = "Ready"
            self.transfer_status._update_text()

    def _change_zoom(self, delta):
        self._apply_zoom(self.zoom_percent + delta)

    def _apply_zoom(self, percent):
        self.zoom_percent = clamp_zoom_percent(percent)
        self._apply_ui_theme()
        if self._persist_settings:
            self._save_settings()
        self.log_box.appendPlainText(f"[INFO] UI Zoom set to {self.zoom_percent}%")

    def eventFilter(self, watched, event):
        """Provide Ctrl + mouse-wheel zoom and URL/file drag-and-drop over UrlInput."""
        etype = event.type()
        url_targets = (
            getattr(self, "url_card", None),
            getattr(self, "url_text", None),
            getattr(self.url_text, "viewport", lambda: None)() if hasattr(self, "url_text") else None,
        )
        if watched in url_targets:
            if etype in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                if self._can_accept_mime(event.mimeData()):
                    self._set_drag_highlight(True)
                    event.acceptProposedAction()
                    return True
            elif etype == QEvent.Type.DragLeave:
                self._set_drag_highlight(False)
                return True
            elif etype == QEvent.Type.Drop:
                self._set_drag_highlight(False)
                if self._handle_mime_drop(event.mimeData()):
                    event.acceptProposedAction()
                    return True
        if etype == QEvent.Type.Wheel:
            delta = event.angleDelta().y()
            if delta and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self._change_zoom(ZOOM_STEP_PERCENT if delta > 0 else -ZOOM_STEP_PERCENT)
                event.accept()
                return True
        return super().eventFilter(watched, event)

    @staticmethod
    def _can_accept_mime(mime) -> bool:
        if mime is None:
            return False
        if mime.hasUrls():
            for qurl in mime.urls():
                if qurl.isLocalFile() or qurl.scheme().lower() in ("http", "https"):
                    return True
        if mime.hasText() and mime.text().strip():
            return True
        return False

    def _set_drag_highlight(self, active: bool) -> None:
        card = getattr(self, "url_card", None)
        if card is None:
            return
        val = "true" if active else "false"
        if card.property("dragActive") != val:
            card.setProperty("dragActive", val)
            card.style().unpolish(card)
            card.style().polish(card)

    def _handle_mime_drop(self, mime) -> bool:
        if mime is None:
            return False
        collected_raw: list[str] = []
        if mime.hasUrls():
            for qurl in mime.urls():
                if qurl.isLocalFile():
                    local_path = qurl.toLocalFile()
                    if local_path:
                        try:
                            collected_raw.extend(extract_urls_from_file(Path(local_path)))
                        except Exception as exc:
                            logger.warning("Failed to ingest dropped file %s: %s", local_path, exc)
                elif qurl.scheme().lower() in ("http", "https"):
                    collected_raw.append(qurl.toString())
        elif mime.hasText():
            collected_raw.extend(extract_urls_from_text(mime.text()))

        if not collected_raw:
            return False
        self._append_urls_to_box(collected_raw, log_prefix="Dropped", raw_count=len(collected_raw))
        self._schedule_preview()
        return True

    def dragEnterEvent(self, event):  # noqa: N802
        if self._can_accept_mime(event.mimeData()):
            self._set_drag_highlight(True)
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):  # noqa: N802
        if self._can_accept_mime(event.mimeData()):
            self._set_drag_highlight(True)
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dragLeaveEvent(self, event):  # noqa: N802
        self._set_drag_highlight(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):  # noqa: N802
        self._set_drag_highlight(False)
        if self._handle_mime_drop(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dropEvent(event)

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

    def _update_batch_nav_icons(self, theme=None):
        resolved_theme = self._active_theme_colors(theme)
        tokens = theme_palette_tokens(resolved_theme)
        nav_btn_qss = (
            "QPushButton { padding: 0px; min-width: 28px; min-height: 28px; "
            "max-width: 28px; max-height: 28px; }"
        )
        for attr_name, icon_name in (("prev_batch_btn", "chevron_left"), ("next_batch_btn", "chevron_right")):
            btn = getattr(self, attr_name, None)
            if btn is None:
                continue
            btn.setText("")
            btn.setStyleSheet(nav_btn_qss)
            color = tokens["text"] if btn.isEnabled() else tokens["muted"]
            btn.setIcon(themed_icon(icon_name, theme=resolved_theme, color=color, size=16))

    def _update_batch_navigation(self):
        count = len(self._batch_urls)
        if not count:
            self.batch_counter_lbl.setText(t("preview.item_counter", "Item {current} / {total}", current=0, total=0))
            self.prev_batch_btn.setEnabled(False)
            self.next_batch_btn.setEnabled(False)
            self._update_batch_nav_icons()
            return
        self.batch_counter_lbl.setText(t("preview.item_counter", "Item {current} / {total}", current=self._current_batch_idx + 1, total=count))
        self.prev_batch_btn.setEnabled(self._current_batch_idx > 0)
        self.next_batch_btn.setEnabled(self._current_batch_idx < count - 1)
        self._update_batch_nav_icons()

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
        self._sync_pick_playlist_button(None)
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
        self._current_preview_pixmap = None
        self.preview_title.setText(t("preview.title_placeholder", "Paste a link to preview it"))
        self.preview_source.setText(t("preview.source_waiting", "Source: waiting for a link"))
        self.preview_details.setText(
            t("preview.details_placeholder", "Title, duration, uploader, and platform will appear here.")
        )
        self.preview_status.setText(t("preview.waiting_status", "Waiting for a link"))
        self.download_thumbnail_btn.setEnabled(False)
        self._update_preview_spec_chips(None)
        self._sync_pick_playlist_button(None)
        self._show_preview_placeholder()
        self._refresh_download_plan_pill()

    def _set_preview_loading(self):
        self._showing_preview_placeholder = False
        self._ghost_step = 0
        self._ghost_timer.start()
        self._current_preview_pixmap = None
        self.preview_title.setText("Loading preview…")
        self.preview_source.setText("Source: loading preview…")
        self.preview_details.setText("Fetching public title, source, and thumbnail…")
        self.preview_status.setText("Waiting for typing to finish…")
        self.download_thumbnail_btn.setEnabled(False)
        self._update_preview_spec_chips(None)
        self._sync_pick_playlist_button(None)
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
        self._current_preview_pixmap = None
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
        self._update_preview_spec_chips(None)
        self._sync_pick_playlist_button(None)
        if hasattr(self, "preview_image"):
            self.preview_image.setPixmap(QPixmap())
            self.preview_image.setText("Thumbnail unavailable")
        self._refresh_download_plan_pill()

    def _apply_preview(self, token, preview):
        if token != self._preview_token:
            return
        self._ghost_timer.stop()
        self._current_preview_data = preview
        if self._is_private_mode():
            cur_url = self._current_preview_url()
            if cur_url:
                self._private_preview_urls.add(cur_url)
            self._current_preview_is_private = True
        else:
            self._current_preview_is_private = False
        if self._batch_urls:
            self._batch_previews[self._current_preview_url()] = preview
        self.preview_title.setText(preview["title"])
        self.preview_source.setText(f"Source: {preview.get('source') or 'Unknown source'}")
        self.preview_details.setText(preview["details"])
        self.preview_status.setText(preview.get("status", "Preview ready"))
        self.download_thumbnail_btn.setEnabled(bool(preview.get("thumbnail_url")))
        self._update_preview_spec_chips(preview)
        self._sync_pick_playlist_button(preview)

        thumbnail_data = preview.get("thumbnail_data")
        pixmap = QPixmap()
        if thumbnail_data and pixmap.loadFromData(thumbnail_data):
            self._showing_preview_placeholder = False
            self._current_preview_pixmap = QPixmap(pixmap)
            if hasattr(self, "preview_image"):
                target = self._target_preview_size()
                self.preview_image.setFixedSize(target)
                self.preview_image.setPixmap(pixmap.scaled(
                    target,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                ))
                self.preview_image.setText("")
        else:
            self._show_preview_placeholder()
        self._refresh_download_plan_pill()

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
            existing_worker = getattr(self, "_download_worker", None)
            if existing_worker is not None and existing_worker.isRunning():
                return
            raw_text = self.url_text.toPlainText()
            clean_res = normalize_and_dedupe_urls(raw_text)
            urls = list(clean_res.urls)

            if not urls:
                self.log_box.appendPlainText("[WARNING] Download clicked but no valid video links found in input box.")
                QMessageBox.warning(self, "No links provided", "Please paste at least one valid video link before clicking Download.")
                return

            if clean_res.removed_duplicates > 0:
                msg = t(
                    "home.cleaned_links_toast",
                    "Cleaned links · removed {count} duplicate(s)",
                    count=clean_res.removed_duplicates,
                )
                self._show_inline_toast(msg)
                self.log_box.appendPlainText(
                    f"[INFO] Removed {clean_res.removed_duplicates} duplicate link(s) from the queue."
                )
            if "\n".join(urls) != raw_text.strip():
                self.url_text.setPlainText("\n".join(urls))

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
                "shorts_filter": str(self.shorts_filter_combo.currentData() or "all"),
                "max_concurrent_downloads": int(self.max_concurrent_spin.value()),
                "batch_pacing": normalize_batch_pacing(self.batch_pacing_combo.currentData()),
                "speed_limit_kbps": self._current_speed_limit_kbps(),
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
                "duplicate_policy": str(self.duplicate_policy_combo.currentData() or "skip"),
                "sponsorblock_mode": str(self.sponsorblock_mode_combo.currentData() or "off"),
                "sponsorblock_categories": self._selected_sponsorblock_categories(),
                "embed_chapters": self.embed_chapters_check.isChecked(),
                "split_chapters": self.split_chapters_check.isChecked(),
                "archive_db_path": str(self._archive_db_path),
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
            if duplicates and settings.get("duplicate_policy", "skip") == "skip":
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
            if self._is_private_mode():
                self._private_queue_urls.update(u for u in urls if u)

            self.download_button.setEnabled(False)
            self._last_run_cancelled = False
            self._queue_paused = False
            self.pause_resume_button.setEnabled(True)
            self._sync_pause_resume_button()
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

            worker = QtDownloadWorker(
                urls,
                settings,
                self,
                archive_db=self.archive_db,
                archive_db_path=self._archive_db_path,
            )
            self._download_worker = worker
            worker.finished.connect(lambda w=worker: self._clear_download_worker(w))
            worker.finished.connect(worker.deleteLater)
            worker.log_emitted.connect(self._on_worker_log_emitted)
            worker.progress_updated.connect(self._on_queue_progress)
            if hasattr(worker, "aggregate_progress_updated"):
                worker.aggregate_progress_updated.connect(self._on_aggregate_progress)
            else:
                worker.progress_updated.connect(self._on_progress_update)
            if hasattr(worker, "queue_snapshot_updated"):
                worker.queue_snapshot_updated.connect(self._on_queue_snapshot_updated)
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
            self.pause_resume_button.setEnabled(False)
            self.cancel_button.setEnabled(False)
            from ...services.errors import classify_error
            err_details = classify_error(err)
            dlg = ErrorAlertDialog(err_details, self)
            dlg.exec()

    def _on_worker_log_emitted(self, message: str) -> None:
        text = str(message or "")
        is_cancelled = bool(
            getattr(self, "_last_run_cancelled", False)
            or (self._download_worker is not None and getattr(self._download_worker, "cancelled", False))
        )
        if is_cancelled and (
            "ERR_CORRUPT_STREAM" in text or "Media Stream Integrity Failed" in text
        ):
            return
        self.log_box.appendPlainText(text)

    def _clear_download_worker(self, worker):
        """Clear ``_download_worker`` when the matching worker finishes."""
        if getattr(self, "_download_worker", None) is worker:
            self._download_worker = None

    def _cancel_download(self):
        if self._download_worker:
            self._last_run_cancelled = True
            self._queue_paused = False
            self._download_worker.cancel()
            self.cancel_button.setEnabled(False)
            self.pause_resume_button.setEnabled(False)
            self._pending_transfer_state = None
            if hasattr(self, "_pending_queue_progress"):
                self._pending_queue_progress.clear()
            timer = getattr(self, "_progress_flush_timer", None)
            if timer is not None and timer.isActive():
                timer.stop()
            if hasattr(self, "transfer_status"):
                self.transfer_status.set_transfer_state(
                    status="Status: Cancelling...",
                    download_rate="0 B/s",
                    upload_rate="0 B/s",
                    transferred=getattr(self.transfer_status, "_last_transferred", "0 B"),
                    eta="—",
                    progress=0,
                )
            self.log_box.appendPlainText("[INFO] Cancellation requested...")
            import threading
            threading.Thread(
                target=_kill_own_ffmpeg_children,
                kwargs={"only_tracked": True},
                name="ggu-cancel-ffmpeg",
                daemon=True,
            ).start()

    def _apply_transfer_state_payload(self, data: dict):
        if isinstance(data, dict) and ("active" in data or "speed_bps" in data):
            self.transfer_status.set_aggregate_telemetry(data)
            return
        raw_status = str(data.get("status") or "Downloading...").strip() or "Downloading..."
        status_text = raw_status if raw_status.startswith("Status:") else f"Status: {raw_status}"
        try:
            progress = float(data.get("progress", 0) or 0)
        except (TypeError, ValueError):
            progress = 0.0
        self.transfer_status.set_transfer_state(
            status=status_text,
            download_rate=str(data.get("download_rate") or "0 B/s"),
            upload_rate=str(data.get("upload_rate") or "0 B/s"),
            transferred=str(data.get("transferred") or "0 B"),
            eta=str(data.get("eta") or "—"),
            progress=progress,
        )

    def _on_aggregate_progress(self, telemetry: dict):
        self._on_progress_update(telemetry)

    def _resolve_queue_row(self, data: dict):
        job_id = str(data.get("job_id") or "").strip()
        url = data.get("url")
        if job_id:
            row = self._queue_row_for_job(job_id, url)
        elif url:
            row = self._queue_row_for_url(url)
        else:
            index = data.get("item_index") or 0
            row = index - 1 if 1 <= index <= self.queue_table.rowCount() else None
            if row is None:
                active_url = getattr(self, "_active_queue_url", "")
                if active_url:
                    row = self._queue_row_for_url(active_url)
        if row is None or row >= self.queue_table.rowCount():
            return None
        return row

    def _apply_queue_progress_payload(self, data: dict):
        row = self._resolve_queue_row(data)
        if row is None:
            return
        progress = data.get("progress") or 0
        self.queue_table.item(row, 3).setText(f"{progress:.0f}%")
        self.queue_table.item(row, 4).setText(data.get("download_rate") or "\u2014")
        self.queue_table.item(row, 5).setText(data.get("eta") or "\u2014")
        self._schedule_queue_snapshot(immediate=False)

    def _flush_pending_progress(self, drop_url: str | None = None, drop_row: int | None = None):
        timer = getattr(self, "_progress_flush_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        pending_transfer = getattr(self, "_pending_transfer_state", None)
        if pending_transfer is not None:
            self._pending_transfer_state = None
            self._apply_transfer_state_payload(pending_transfer)
            self._last_transfer_flush_at = time.monotonic()

        pending_queue = getattr(self, "_pending_queue_progress", None)
        if pending_queue:
            items = list(pending_queue.items())
            pending_queue.clear()
            for _key, payload in items:
                if drop_url and payload.get("url") == drop_url:
                    continue
                resolved = self._resolve_queue_row(payload)
                if drop_row is not None and resolved == drop_row:
                    continue
                self._apply_queue_progress_payload(payload)
            self._last_queue_flush_at = time.monotonic()

    def _on_progress_update(self, data):
        payload = dict(data) if isinstance(data, dict) else {}
        now = time.monotonic()
        if now - getattr(self, "_last_transfer_flush_at", 0.0) >= 0.10:
            self._pending_transfer_state = None
            self._apply_transfer_state_payload(payload)
            self._last_transfer_flush_at = now
        else:
            self._pending_transfer_state = payload
            if not self._progress_flush_timer.isActive():
                self._progress_flush_timer.start()

    def _on_status_update(self, status):
        raw_status = str(status or "").strip()
        status_text = raw_status if raw_status.startswith("Status:") else f"Status: {raw_status}"
        norm = raw_status.lower().rstrip(".!")
        if norm in {"ready", "idle", "cancelled", "canceled"}:
            self.transfer_status.set_transfer_state(
                status=status_text,
                download_rate="0 B/s",
                upload_rate="0 B/s",
                transferred="0 B",
                eta="—",
                progress=0,
            )
        else:
            self.transfer_status._last_status = status_text
            self.transfer_status.status_label.setText(status_text)

    @staticmethod
    def _tab_label(text):
        """Escape literal '&' as '&&' so Qt renders ampersands instead of mnemonics."""
        return _escape_qt_amp(text)

    def _sync_queue_retry_state(self, failed_count: int = 0) -> None:
        btn = getattr(self, "queue_retry_btn", None)
        if btn is None:
            return
        has_failed = bool(failed_count > 0)
        btn.setEnabled(has_failed)
        prop_val = "true" if has_failed else "false"
        if btn.property("hasFailed") != prop_val:
            btn.setProperty("hasFailed", prop_val)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        resolved_theme = self._active_theme_colors()
        tokens = theme_palette_tokens(resolved_theme)
        icon_color = tokens["warn_fg"] if has_failed else tokens["text"]
        btn.setIcon(themed_icon("history", theme=resolved_theme, color=icon_color, size=13))

    # ---- Download queue panel -------------------------------------------------

    def _queue_reset(self, pairs):
        """(Re)build queue rows from a list of (title, url) planned items."""
        self._pending_transfer_state = None
        self._last_transfer_flush_at = 0.0
        if hasattr(self, "_pending_queue_progress"):
            self._pending_queue_progress.clear()
        self._last_queue_flush_at = 0.0
        timer = getattr(self, "_progress_flush_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        if hasattr(self, "transfer_status"):
            self.transfer_status.set_transfer_state(
                status="Status: Starting queue...",
                download_rate="0 B/s",
                upload_rate="0 B/s",
                transferred="0 B",
                eta="—",
                progress=0,
            )
        self._queue_rows = {}
        self._queue_job_ids = {}
        self._queue_final_files = {}
        self._active_queue_url = ""
        self._queue_paused = False
        self.queue_table.setRowCount(0)
        self._sync_queue_retry_state(0)
        # Keep Clear Queue disabled while downloads are in progress to prevent
        # table corruption; it is re-enabled in _on_queue_completed.
        self.queue_clear_btn.setEnabled(False)
        for index, entry in enumerate(pairs, 1):
            if isinstance(entry, DownloadJob):
                title = entry.title or entry.url
                url = entry.url
                job_id = entry.job_id
            elif len(entry) >= 3:
                title, url, job_id = entry[0], entry[1], str(entry[2] or "").strip()
            else:
                title, url = entry[0], entry[1]
                job_id = ""
            row = self.queue_table.rowCount()
            self.queue_table.insertRow(row)
            num_item = QTableWidgetItem(str(index))
            if job_id:
                num_item.setData(Qt.ItemDataRole.UserRole, job_id)
            title_item = QTableWidgetItem(title or url)
            title_item.setToolTip(url)
            title_item.setData(Qt.ItemDataRole.UserRole, url)
            status_item = QTableWidgetItem("Queued")
            for column, item in enumerate((num_item, title_item, status_item,
                                           QTableWidgetItem("\u2014"),
                                           QTableWidgetItem("\u2014"),
                                           QTableWidgetItem("\u2014"))):
                self.queue_table.setItem(row, column, item)
        self._rebuild_queue_row_indices()
        self._sync_pause_resume_button()
        self._update_dock_counts()
        self._schedule_queue_snapshot(immediate=True)

    def _rebuild_queue_row_indices(self) -> None:
        self._queue_rows = {}
        self._queue_job_ids = {}
        if not hasattr(self, "queue_table"):
            return
        for row in range(self.queue_table.rowCount()):
            num_item = self.queue_table.item(row, 0)
            if num_item is not None:
                num_item.setText(str(row + 1))
                jid = str(num_item.data(Qt.ItemDataRole.UserRole) or "").strip()
                if jid:
                    self._queue_job_ids[jid] = row
            title_item = self.queue_table.item(row, 1)
            if title_item is not None:
                url = str(title_item.data(Qt.ItemDataRole.UserRole) or "").strip()
                if url:
                    self._queue_rows.setdefault(url, row)

    def _row_job_id(self, row: int) -> str:
        if not hasattr(self, "queue_table") or row < 0 or row >= self.queue_table.rowCount():
            return ""
        num_item = self.queue_table.item(row, 0)
        return str(num_item.data(Qt.ItemDataRole.UserRole) or "").strip() if num_item is not None else ""

    def _row_url(self, row: int) -> str:
        if not hasattr(self, "queue_table") or row < 0 or row >= self.queue_table.rowCount():
            return ""
        title_item = self.queue_table.item(row, 1)
        if title_item is None:
            return ""
        return str(title_item.data(Qt.ItemDataRole.UserRole) or title_item.text() or "").strip()

    def _queue_row_for_job(self, job_id: str | None = None, url: str | None = None):
        jid = str(job_id or "").strip()
        if jid:
            row = self._queue_job_ids.get(jid)
            if row is not None and row < self.queue_table.rowCount():
                return row
        if url:
            return self._queue_row_for_url(url)
        return None

    def _queue_row_for_url(self, url):
        row = self._queue_rows.get(url)
        if row is None or row >= self.queue_table.rowCount():
            return None
        return row

    def _record_queued_history_batch(self, items, format_type="", fingerprint=""):
        """Batch-write Queued entries into history.json in a single atomic save."""
        if not items or not self._should_persist_history():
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
        base_theme = normalize_theme(self._config.get("theme_colors"))
        resolved = build_incognito_theme(base_theme) if self._is_private_mode() else base_theme
        tokens = theme_palette_tokens(resolved)
        if role == "downloading":
            return tokens["info"]
        if role == "completed":
            return tokens["success"]
        if role in ("cancelled", "paused", "skipped"):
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

    def _queue_set_status_by_row(self, row, status, color_role=None):
        if row is None or row < 0 or row >= self.queue_table.rowCount():
            return
        item = self.queue_table.item(row, 2)
        if item is None:
            return
        item.setText(status)
        if color_role:
            role = str(color_role)
            if role.startswith("#"):
                item.setForeground(QColor(role))
            else:
                item.setData(Qt.ItemDataRole.UserRole, role)
                item.setForeground(QColor(self._queue_status_color(role)))

    def _queue_set_status(self, url, status, color_role=None):
        row = self._queue_row_for_url(url)
        self._queue_set_status_by_row(row, status, color_role=color_role)

    def _reorder_queue_rows(self, new_row_order: list[int]) -> None:
        row_count = self.queue_table.rowCount()
        if len(new_row_order) != row_count or new_row_order == list(range(row_count)):
            return
        col_count = self.queue_table.columnCount()
        taken_rows: list[list[QTableWidgetItem | None]] = []
        for r in range(row_count):
            taken_rows.append([self.queue_table.takeItem(r, c) for c in range(col_count)])
        for target_r, src_r in enumerate(new_row_order):
            for c in range(col_count):
                item = taken_rows[src_r][c]
                if item is not None:
                    self.queue_table.setItem(target_r, c, item)
        self._rebuild_queue_row_indices()

    def _on_queue_snapshot_updated(self, snapshots: list) -> None:
        if not hasattr(self, "queue_table") or not isinstance(snapshots, list):
            return
        row_count = self.queue_table.rowCount()
        if row_count == 0 or not snapshots:
            return

        used_rows: set[int] = set()
        matched_rows: list[int] = []
        matched_snaps: list[tuple[int, dict]] = []

        for snap in snapshots:
            if not isinstance(snap, dict):
                continue
            jid = str(snap.get("job_id") or "").strip()
            url = str(snap.get("url") or "").strip()
            found_row = None
            if jid:
                candidate = self._queue_job_ids.get(jid)
                if candidate is not None and candidate not in used_rows and candidate < row_count:
                    found_row = candidate
            if found_row is None and url:
                for r in range(row_count):
                    if r not in used_rows and self._row_url(r) == url:
                        found_row = r
                        break
            if found_row is not None:
                used_rows.add(found_row)
                if jid:
                    num_item = self.queue_table.item(found_row, 0)
                    if num_item is not None and not str(num_item.data(Qt.ItemDataRole.UserRole) or "").strip():
                        num_item.setData(Qt.ItemDataRole.UserRole, jid)
                        self._queue_job_ids[jid] = found_row
                matched_rows.append(found_row)
                matched_snaps.append((found_row, snap))

        if len(matched_rows) == row_count and matched_rows != list(range(row_count)):
            self._reorder_queue_rows(matched_rows)
            matched_snaps = [(idx, snap) for idx, (_old, snap) in enumerate(matched_snaps)]
        else:
            self._rebuild_queue_row_indices()

        for row, snap in matched_snaps:
            if row >= self.queue_table.rowCount():
                continue
            raw_title = str(snap.get("title") or "").strip()
            if raw_title:
                title_item = self.queue_table.item(row, 1)
                if title_item is not None and (not title_item.text() or title_item.text() == self._row_url(row)):
                    title_item.setText(raw_title)
            status_val = str(snap.get("status") or "").strip().lower()
            status_item = self.queue_table.item(row, 2)
            cur_role = str(status_item.data(Qt.ItemDataRole.UserRole) or "").strip().lower() if status_item else ""
            if status_val == "paused":
                self._queue_set_status_by_row(row, t("queue.status_paused", "Paused"), "paused")
                speed_item = self.queue_table.item(row, 4)
                eta_item = self.queue_table.item(row, 5)
                if speed_item is not None:
                    speed_item.setText("\u2014")
                if eta_item is not None:
                    eta_item.setText("\u2014")
            elif status_val == "queued" and cur_role in ("paused", "", "queued"):
                self._queue_set_status_by_row(row, "Queued", "queued")
            elif status_val == "downloading" and cur_role not in ("completed", "failed", "skipped", "cancelled"):
                self._queue_set_status_by_row(row, "Downloading", "downloading")
            elif status_val == "retrying":
                self._queue_set_status_by_row(row, "Retrying", "downloading")

        self._sync_pause_resume_button()

    def _on_queue_items_planned(self, pairs):
        self._queue_reset(pairs)
        if self._is_private_mode():
            self._private_queue_urls.update(url for _title, url in pairs if url)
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
        self._schedule_queue_snapshot(immediate=True)
        if self._tray_state == "downloading":
            self._refresh_tray_appearance()

    def _on_queue_progress(self, data):
        payload = dict(data) if isinstance(data, dict) else {}
        now = time.monotonic()
        if now - getattr(self, "_last_queue_flush_at", 0.0) >= 0.10:
            self._apply_queue_progress_payload(payload)
            self._last_queue_flush_at = now
        else:
            key = payload.get("job_id") or payload.get("url") or payload.get("item_index") or getattr(self, "_active_queue_url", "") or 0
            self._pending_queue_progress[key] = payload
            if not self._progress_flush_timer.isActive():
                self._progress_flush_timer.start()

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
        payload = result if isinstance(result, dict) else {}
        job_id = str((payload.get("job") or {}).get("job_id") or payload.get("job_id") or "").strip()
        row = self._queue_row_for_job(job_id, url)
        self._flush_pending_progress(drop_url=url, drop_row=row)
        if row is not None:
            if job_id:
                num_item = self.queue_table.item(row, 0)
                if num_item is not None:
                    num_item.setData(Qt.ItemDataRole.UserRole, job_id)
                    self._queue_job_ids[job_id] = row
            if payload.get("title"):
                title_item = self.queue_table.item(row, 1)
                if title_item is not None and (not title_item.text() or title_item.text() == url):
                    title_item.setText(str(payload["title"]))
            self.queue_table.item(row, 3).setText("100%" if succeeded else "\u2014")
            self.queue_table.item(row, 4).setText("\u2014")
            self.queue_table.item(row, 5).setText("\u2014")
        if succeeded:
            is_skipped = bool(
                payload.get("skipped")
                or (payload.get("job") or {}).get("status") == "skipped"
            )
            if is_skipped:
                raw_label = str(
                    payload.get("status_label")
                    or (payload.get("job") or {}).get("status_label")
                    or ""
                ).strip()
                if raw_label == "Skipped (Already best quality)":
                    status_text = t("queue.status_skipped_best", "Skipped (Already best quality)")
                elif raw_label == "Skipped (Duplicate)" or not raw_label:
                    status_text = t("queue.status_skipped_duplicate", "Skipped (Duplicate)")
                else:
                    status_text = raw_label
                self._queue_set_status_by_row(row, status_text, "skipped")
            else:
                self._queue_set_status_by_row(row, "Completed", "completed")
        else:
            is_cancelled = bool(
                (payload.get("job") or {}).get("status") == "cancelled"
                or (self._download_worker is not None and self._download_worker.cancelled)
            )
            if is_cancelled:
                self._queue_set_status_by_row(row, "Cancelled", "cancelled")
                self._sync_pause_resume_button()
                self._schedule_queue_snapshot(immediate=True)
                return
            details = self._failed_by_url.get(url)
            if details is None and (payload.get("error") or payload.get("error_code")):
                from ...services.errors import classify_error
                details = classify_error(payload.get("error") or payload.get("error_code"), context=url)
            if details is not None:
                self._apply_queue_failure_details(url, details)
            else:
                self._queue_set_status_by_row(row, "Failed", "failed")
        self._sync_pause_resume_button()
        self._schedule_queue_snapshot(immediate=True)
        if self._tray_state == "downloading":
            self._refresh_tray_appearance()

    def _on_queue_completed(self, _success_count, _failure_count):
        self._flush_pending_progress()
        # Anything still marked queued was skipped (cancel or duplicate skip).
        for row in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row, 2)
            if item and item.text() == "Queued":
                item.setText(t("queue.status_skipped", "Skipped"))
        failed_rows = sum(
            1
            for r in range(self.queue_table.rowCount())
            if (self.queue_table.item(r, 2) or QTableWidgetItem("")).text().startswith("Failed")
        )
        failed_count = max(failed_rows, len(self._failed_this_run))
        self._sync_queue_retry_state(failed_count)
        self.queue_recovery_btn.setEnabled(bool(self._failed_this_run))
        unfinished_jobs = [j for j in self._collect_queue_jobs_from_table() if not j.is_terminal]
        if not unfinished_jobs:
            snap_timer = getattr(self, "_queue_snapshot_timer", None)
            if snap_timer is not None and snap_timer.isActive():
                snap_timer.stop()
            db = getattr(self, "archive_db", None)
            if db is not None and not getattr(db, "_closed", False) and self._should_persist_history():
                try:
                    db.clear_queue_snapshot()
                except Exception as exc:
                    logger.warning("Failed clearing queue snapshot on completion: %s", exc)
        else:
            self._schedule_queue_snapshot(immediate=True)

    def _clear_queue_view(self):
        self._pending_transfer_state = None
        self._last_transfer_flush_at = 0.0
        if hasattr(self, "_pending_queue_progress"):
            self._pending_queue_progress.clear()
        self._last_queue_flush_at = 0.0
        timer = getattr(self, "_progress_flush_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        if hasattr(self, "transfer_status"):
            self.transfer_status.set_transfer_state(
                status="Status: Ready",
                download_rate="0 B/s",
                upload_rate="0 B/s",
                transferred="0 B",
                eta="—",
                progress=0,
            )
        self._queue_rows = {}
        self._queue_job_ids = {}
        self._queue_paused = False
        self.queue_table.setRowCount(0)
        self.queue_clear_btn.setEnabled(False)
        self._sync_queue_retry_state(0)
        self._sync_pause_resume_button()
        self._update_dock_counts()
        snap_timer = getattr(self, "_queue_snapshot_timer", None)
        if snap_timer is not None and snap_timer.isActive():
            snap_timer.stop()
        db = getattr(self, "archive_db", None)
        if db is not None and not getattr(db, "_closed", False) and self._should_persist_history():
            try:
                db.clear_queue_snapshot()
            except Exception as exc:
                logger.warning("Failed clearing queue snapshot: %s", exc)

    def _resolve_archive_db_path(self) -> Path:
        explicit = self._config.get("archive_db_path")
        if explicit:
            return Path(explicit)
        mgr = getattr(self, "settings_manager", None) or settings_manager
        mgr_path = getattr(mgr, "path", None)
        if mgr_path:
            return Path(mgr_path).parent / "archive.db"
        loaded_source = getattr(mgr, "_loaded_source", None)
        if loaded_source:
            return Path(loaded_source).parent / "archive.db"
        cfg_file = get_config_file()
        if cfg_file:
            return Path(cfg_file).parent / "archive.db"
        return Path(get_config_dir()) / "archive.db"

    def _collect_queue_jobs_from_table(self) -> list[DownloadJob]:
        if not hasattr(self, "queue_table"):
            return []
        jobs: list[DownloadJob] = []
        fmt = str(self._config.get("format", "video"))
        quality = str(self._config.get("quality", ""))
        out_fmt = str(self._config.get("output_format", ""))
        out_dir = str(self._config.get("output_dir", ""))
        for row in range(self.queue_table.rowCount()):
            title_item = self.queue_table.item(row, 1)
            status_item = self.queue_table.item(row, 2)
            prog_item = self.queue_table.item(row, 3)
            speed_item = self.queue_table.item(row, 4)
            eta_item = self.queue_table.item(row, 5)

            url = ""
            title = ""
            if title_item is not None:
                url = str(title_item.data(Qt.ItemDataRole.UserRole) or title_item.text() or "").strip()
                title = str(title_item.text() or "").strip()
            if not url:
                continue

            role = str(status_item.data(Qt.ItemDataRole.UserRole) or "").strip().lower() if status_item else ""
            raw_status = str(status_item.text() or "").strip() if status_item else ""
            lower_status = raw_status.lower()
            if role == "downloading" or lower_status.startswith("downloading"):
                status = JobStatus.DOWNLOADING
            elif role == "completed" or lower_status.startswith("completed"):
                status = JobStatus.COMPLETED
            elif role == "skipped" or lower_status.startswith("skipped"):
                status = JobStatus.SKIPPED
            elif role == "failed" or lower_status.startswith("failed"):
                status = JobStatus.FAILED
            elif role == "cancelled" or lower_status.startswith("cancelled"):
                status = JobStatus.CANCELLED
            elif lower_status.startswith("paused"):
                status = JobStatus.PAUSED
            elif lower_status.startswith("retrying"):
                status = JobStatus.RETRYING
            else:
                status = JobStatus.QUEUED

            progress = 0.0
            if prog_item is not None:
                raw_prog = str(prog_item.text() or "").replace("%", "").strip()
                try:
                    progress = float(raw_prog)
                except ValueError:
                    progress = 0.0

            stored_job_id = self._row_job_id(row)
            jobs.append(
                DownloadJob(
                    url=url,
                    title="" if title == url else title,
                    format=fmt,
                    quality=quality,
                    output_format=out_fmt,
                    output_dir=out_dir,
                    status=status,
                    status_label=raw_status if status == JobStatus.SKIPPED else "",
                    progress=progress,
                    speed=str(speed_item.text() or "0 B/s") if speed_item else "0 B/s",
                    eta=str(eta_item.text() or "—") if eta_item else "—",
                    job_id=stored_job_id,
                    extra={"job_id": stored_job_id or f"ui-row-{row}:{url}"},
                )
            )
        return jobs

    def _schedule_queue_snapshot(self, *, immediate: bool = False) -> None:
        db = getattr(self, "archive_db", None)
        if db is None or getattr(db, "_closed", False):
            return
        timer = getattr(self, "_queue_snapshot_timer", None)
        if immediate:
            if timer is not None and timer.isActive():
                timer.stop()
            self._persist_queue_snapshot_now()
        elif timer is not None:
            timer.start()

    def _persist_queue_snapshot_now(self) -> None:
        if not self._should_persist_history():
            return
        db = getattr(self, "archive_db", None)
        if db is None or getattr(db, "_closed", False):
            return
        jobs = self._collect_queue_jobs_from_table()
        try:
            if jobs:
                db.save_queue_snapshot(jobs)
            else:
                db.clear_queue_snapshot()
        except Exception as exc:
            logger.warning("Failed persisting UI queue snapshot: %s", exc)

    def _sync_top_zone_spacing(self) -> None:
        top_zone = getattr(self, "_top_zone_layout", None)
        banner = getattr(self, "queue_restore_banner", None)
        if top_zone is not None and banner is not None:
            top_zone.setSpacing(6 if not banner.isHidden() else 0)

    def _check_unfinished_queue_on_startup(self) -> None:
        db = getattr(self, "archive_db", None)
        banner = getattr(self, "queue_restore_banner", None)
        if db is None or banner is None or getattr(db, "_closed", False):
            self._pending_restore_jobs = []
            return
        try:
            unfinished = db.load_unfinished_queue()
        except Exception as exc:
            logger.warning("Failed loading unfinished queue snapshot: %s", exc)
            unfinished = []
        self._pending_restore_jobs = list(unfinished)
        if self._pending_restore_jobs:
            banner.show_unfinished(len(self._pending_restore_jobs))
        else:
            banner.hide()
        self._sync_top_zone_spacing()

    def _restore_unfinished_queue(self) -> None:
        jobs = list(getattr(self, "_pending_restore_jobs", []) or [])
        if not jobs:
            db = getattr(self, "archive_db", None)
            if db is not None and not getattr(db, "_closed", False):
                try:
                    jobs = db.load_unfinished_queue()
                except Exception as exc:
                    logger.warning("Failed reloading unfinished queue: %s", exc)
                    jobs = []
        banner = getattr(self, "queue_restore_banner", None)
        if banner is not None:
            banner.hide()
        self._sync_top_zone_spacing()
        self._pending_restore_jobs = []
        if not jobs:
            return

        pairs = [(job.title or job.url, job.url, job.job_id) for job in jobs if job.url]
        if pairs:
            self._queue_reset(pairs)
            for row, job in enumerate(jobs):
                if row >= self.queue_table.rowCount():
                    break
                if job.status == JobStatus.PAUSED:
                    self._queue_set_status_by_row(row, t("queue.status_paused", "Paused"), "paused")
                elif job.status == JobStatus.RETRYING:
                    self._queue_set_status_by_row(row, "Retrying", "downloading")
                if job.progress > 0:
                    prog_item = self.queue_table.item(row, 3)
                    if prog_item is not None:
                        prog_item.setText(f"{job.progress:.0f}%")
            self.queue_clear_btn.setEnabled(True)
            self._sync_pause_resume_button()
            if hasattr(self, "transfer_status"):
                self.transfer_status.set_transfer_state(
                    status="Status: Ready",
                    download_rate="0 B/s",
                    upload_rate="0 B/s",
                    transferred="0 B",
                    eta="—",
                    progress=0,
                )
            existing = [line.strip() for line in self.url_text.toPlainText().splitlines() if line.strip()]
            merged_urls = list(dict.fromkeys([*existing, *(entry[1] for entry in pairs)]))
            self.url_text.setPlainText("\n".join(merged_urls))
            self.log_box.appendPlainText(
                f"[INFO] Restored {len(pairs)} unfinished download(s) from previous session."
            )

    def _dismiss_unfinished_queue(self) -> None:
        self._pending_restore_jobs = []
        banner = getattr(self, "queue_restore_banner", None)
        if banner is not None:
            banner.hide()
        self._sync_top_zone_spacing()
        if not self._should_persist_history():
            return
        db = getattr(self, "archive_db", None)
        if db is not None and not getattr(db, "_closed", False):
            try:
                db.clear_queue_snapshot()
            except Exception as exc:
                logger.warning("Failed clearing dismissed queue snapshot: %s", exc)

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

    # ---- Pause/Resume & Queue Context Menu -----------------------------------

    def _row_status_info(self, row: int) -> tuple[str, str]:
        if not hasattr(self, "queue_table") or row < 0 or row >= self.queue_table.rowCount():
            return "", ""
        item = self.queue_table.item(row, 2)
        if item is None:
            return "", ""
        role = str(item.data(Qt.ItemDataRole.UserRole) or "").strip().lower()
        text = str(item.text() or "").strip().lower()
        return role, text

    @staticmethod
    def _is_row_paused(role: str, text: str) -> bool:
        return role == "paused" or text.startswith("paused")

    @staticmethod
    def _is_row_downloading(role: str, text: str) -> bool:
        return role == "downloading" or text.startswith("downloading") or text.startswith("retrying")

    @staticmethod
    def _is_row_terminal(role: str, text: str) -> bool:
        return role in ("completed", "skipped", "failed", "cancelled") or any(
            text.startswith(prefix) for prefix in ("completed", "skipped", "failed", "cancelled")
        )

    def _sync_pause_resume_button(self) -> None:
        btn = getattr(self, "pause_resume_button", None)
        if btn is None:
            return
        worker = getattr(self, "_download_worker", None)
        worker_active = worker is not None
        has_paused = False
        has_active_or_queued = False
        if hasattr(self, "queue_table"):
            for row in range(self.queue_table.rowCount()):
                role, text = self._row_status_info(row)
                if self._is_row_paused(role, text):
                    has_paused = True
                elif not self._is_row_terminal(role, text):
                    has_active_or_queued = True

        if worker_active:
            btn.setEnabled(has_paused or has_active_or_queued or bool(getattr(self, "_queue_paused", False)))
            paused_mode = bool(getattr(self, "_queue_paused", False)) or (has_paused and not has_active_or_queued)
        else:
            paused_mode = has_paused
            btn.setEnabled(has_paused)

        self._queue_paused = paused_mode
        btn.setText(t("home.resume_btn", "Resume") if paused_mode else t("home.pause_btn", "Pause"))
        resolved_theme = self._active_theme_colors()
        tokens = theme_palette_tokens(resolved_theme)
        icon_name = "download" if paused_mode else "pause"
        btn.setIcon(themed_icon(icon_name, theme=resolved_theme, color=tokens["text"], size=18))

    def _toggle_pause_resume_queue(self) -> None:
        worker = getattr(self, "_download_worker", None)
        if worker is not None:
            if getattr(self, "_queue_paused", False):
                if hasattr(worker, "resume_all"):
                    worker.resume_all()
                elif hasattr(worker, "engine"):
                    worker.engine.resume_all()
                for row in range(self.queue_table.rowCount()):
                    role, text = self._row_status_info(row)
                    if self._is_row_paused(role, text):
                        self._queue_set_status_by_row(row, "Queued", "queued")
                self._queue_paused = False
                self.log_box.appendPlainText("[INFO] Resumed paused queue items.")
            else:
                if hasattr(worker, "pause_all"):
                    worker.pause_all()
                elif hasattr(worker, "engine"):
                    worker.engine.pause_all()
                for row in range(self.queue_table.rowCount()):
                    role, text = self._row_status_info(row)
                    if not self._is_row_terminal(role, text) and not self._is_row_paused(role, text):
                        self._queue_set_status_by_row(row, t("queue.status_paused", "Paused"), "paused")
                self._queue_paused = True
                self.log_box.appendPlainText("[INFO] Pausing active queue items...")
            self._sync_pause_resume_button()
            self._schedule_queue_snapshot(immediate=True)
            return

        # Idle with paused rows: resume them by starting the queue
        resume_urls: list[str] = []
        if hasattr(self, "queue_table"):
            for row in range(self.queue_table.rowCount()):
                role, text = self._row_status_info(row)
                if self._is_row_paused(role, text) or not self._is_row_terminal(role, text):
                    u = self._row_url(row)
                    if u and u not in resume_urls:
                        resume_urls.append(u)
        if resume_urls:
            self.url_text.setPlainText("\n".join(resume_urls))
            self._start_download()

    def _build_queue_context_menu(self, row: int) -> QMenu:
        menu = QMenu(self)
        role, text = self._row_status_info(row)
        url = self._row_url(row)
        worker = getattr(self, "_download_worker", None)
        worker_running = bool(worker is not None and (not hasattr(worker, "isRunning") or worker.isRunning()))
        is_paused = self._is_row_paused(role, text)
        is_downloading = self._is_row_downloading(role, text)
        is_terminal = self._is_row_terminal(role, text)
        is_failed_or_cancelled = role in ("failed", "cancelled") or text.startswith("failed") or text.startswith("cancelled")

        act_pause = menu.addAction(t("queue.ctx_pause", "Pause"))
        act_pause.setEnabled(worker is not None and not is_terminal and not is_paused)
        act_pause.triggered.connect(lambda _checked=False, r=row: self._pause_queue_row(r))

        act_resume = menu.addAction(t("queue.ctx_resume", "Resume"))
        act_resume.setEnabled(is_paused)
        act_resume.triggered.connect(lambda _checked=False, r=row: self._resume_queue_row(r))

        act_move_top = menu.addAction(t("queue.ctx_move_to_top", "Move to Top"))
        act_move_top.setEnabled(row > 0 and not is_terminal and not is_downloading)
        act_move_top.triggered.connect(lambda _checked=False, r=row: self._move_queue_row_to_top(r))

        act_retry = menu.addAction(t("queue.ctx_retry", "Retry"))
        act_retry.setEnabled(is_failed_or_cancelled and not worker_running and bool(url))
        act_retry.triggered.connect(lambda _checked=False, r=row: self._retry_queue_row(r))

        menu.addSeparator()

        act_copy = menu.addAction(t("queue.ctx_copy_url", "Copy URL"))
        act_copy.setEnabled(bool(url))
        act_copy.triggered.connect(lambda _checked=False, r=row: self._copy_queue_row_url(r))

        act_remove = menu.addAction(t("queue.ctx_remove", "Remove from Queue"))
        act_remove.setEnabled(not is_downloading)
        act_remove.triggered.connect(lambda _checked=False, r=row: self._remove_queue_row(r))

        act_open_folder = menu.addAction(t("queue.ctx_open_folder", "Open Save Folder"))
        act_open_folder.triggered.connect(lambda _checked=False, r=row: self._open_queue_row_folder(r))

        queue_actions = {
            "pause": act_pause,
            "resume": act_resume,
            "move_to_top": act_move_top,
            "retry": act_retry,
            "copy_url": act_copy,
            "remove": act_remove,
            "open_folder": act_open_folder,
        }

        if self._find_file_viewer_command() is not None:
            is_completed = (
                role in ("completed", "done")
                or text.startswith("completed")
                or text.startswith("done")
            )
            final_file = self._row_final_file(row)
            act_open_viewer = menu.addAction(
                t("queue.ctx_open_in_viewer", "Open in GGU Viewer")
            )
            act_open_viewer.setEnabled(
                bool(is_completed and final_file and Path(final_file).exists())
            )
            act_open_viewer.triggered.connect(
                lambda _checked=False, r=row: self._open_queue_row_in_viewer(r)
            )
            queue_actions["open_in_viewer"] = act_open_viewer

        menu._queue_actions = queue_actions  # type: ignore[attr-defined]
        sync_widget_tree_palettes(menu, self._config.get("theme_colors"))
        return menu

    def _show_queue_context_menu(self, pos) -> None:
        if not hasattr(self, "queue_table"):
            return
        index = self.queue_table.indexAt(pos)
        row = index.row() if index.isValid() else self.queue_table.currentRow()
        if row < 0 or row >= self.queue_table.rowCount():
            return
        menu = self._build_queue_context_menu(row)
        menu.exec(self.queue_table.viewport().mapToGlobal(pos))

    def _pause_queue_row(self, row: int) -> bool:
        if row < 0 or row >= self.queue_table.rowCount():
            return False
        key = self._row_job_id(row) or self._row_url(row)
        worker = getattr(self, "_download_worker", None)
        ok = False
        if worker is not None:
            if hasattr(worker, "pause_job"):
                ok = bool(worker.pause_job(key))
            elif hasattr(worker, "engine"):
                ok = bool(worker.engine.pause_job(key))
        if ok or worker is not None:
            self._queue_set_status_by_row(row, t("queue.status_paused", "Paused"), "paused")
            self._sync_pause_resume_button()
            self._schedule_queue_snapshot(immediate=True)
        return ok

    def _resume_queue_row(self, row: int) -> bool:
        if row < 0 or row >= self.queue_table.rowCount():
            return False
        url = self._row_url(row)
        key = self._row_job_id(row) or url
        worker = getattr(self, "_download_worker", None)
        if worker is not None:
            ok = False
            if hasattr(worker, "resume_job"):
                ok = bool(worker.resume_job(key))
            elif hasattr(worker, "engine"):
                ok = bool(worker.engine.resume_job(key))
            self._queue_set_status_by_row(row, "Queued", "queued")
            self._sync_pause_resume_button()
            self._schedule_queue_snapshot(immediate=True)
            return ok
        if url:
            self.url_text.setPlainText(url)
            self._start_download()
            return True
        return False

    def _move_queue_row_to_top(self, row: int) -> bool:
        row_count = self.queue_table.rowCount()
        if row <= 0 or row >= row_count:
            return False
        role, text = self._row_status_info(row)
        if self._is_row_terminal(role, text) or self._is_row_downloading(role, text):
            return False
        key = self._row_job_id(row) or self._row_url(row)
        worker = getattr(self, "_download_worker", None)
        if worker is not None:
            if hasattr(worker, "move_job_to_top"):
                worker.move_job_to_top(key)
            elif hasattr(worker, "engine"):
                worker.engine.move_job_to_top(key)

        target_row = 0
        for r in range(row_count):
            r_role, r_text = self._row_status_info(r)
            if not self._is_row_terminal(r_role, r_text) and not self._is_row_downloading(r_role, r_text):
                target_row = r
                break
        if row > target_row:
            order = list(range(row_count))
            moved = order.pop(row)
            order.insert(target_row, moved)
            self._reorder_queue_rows(order)
            self._schedule_queue_snapshot(immediate=True)
            return True
        return False

    def _retry_queue_row(self, row: int) -> bool:
        url = self._row_url(row)
        if not url:
            return False
        self.url_text.setPlainText(url)
        self._start_download()
        return True

    def _copy_queue_row_url(self, row: int) -> bool:
        url = self._row_url(row)
        if not url:
            return False
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            self.suppress_clipboard_watcher()
            clipboard.setText(url)
            return True
        return False

    def _remove_queue_row(self, row: int) -> bool:
        if not hasattr(self, "queue_table") or row < 0 or row >= self.queue_table.rowCount():
            return False
        role, text = self._row_status_info(row)
        if self._is_row_downloading(role, text):
            return False
        self.queue_table.removeRow(row)
        self._rebuild_queue_row_indices()
        self._sync_pause_resume_button()
        self._update_dock_counts()
        self._schedule_queue_snapshot(immediate=True)
        return True

    def _open_queue_row_folder(self, _row: int) -> None:
        self._open_output_folder()

    def _find_file_viewer_command(self):
        host = getattr(self, "plugin_host", None)
        if host is None:
            return None
        try:
            for entry in host.list_active_commands():
                if entry.id == "file_viewer.open_path" and host.is_active(entry.plugin_id):
                    return entry
        except Exception:
            return None
        return None

    def _row_final_file(self, row: int) -> str:
        if not hasattr(self, "queue_table") or row < 0 or row >= self.queue_table.rowCount():
            return ""
        title_item = self.queue_table.item(row, 1)
        if title_item is not None:
            stored = str(title_item.data(Qt.ItemDataRole.UserRole + 2) or "").strip()
            if stored:
                return stored
        url = self._row_url(row)
        if url:
            return str(getattr(self, "_queue_final_files", {}).get(url, "") or "").strip()
        return ""

    def _open_queue_row_in_viewer(self, row: int) -> bool:
        final_file = self._row_final_file(row)
        if not final_file or not Path(final_file).exists():
            return False
        cmd = self._find_file_viewer_command()
        if cmd is None or not callable(cmd.callback):
            return False
        try:
            return bool(cmd.callback(final_file))
        except Exception as exc:
            logger.debug("file_viewer.open_path invocation failed: %s", exc)
            return False

    # ---- Batch import / export ------------------------------------------------

    @staticmethod
    def _extract_urls_from_text(text):
        """Pull unique cleaned http(s)/www URLs out of arbitrary text, CSV, or JSON."""
        return extract_urls_from_text(text)

    def _append_urls_to_box(self, urls, log_prefix="Imported", raw_count=None):
        existing_res = normalize_and_dedupe_urls(self.url_text.toPlainText())
        existing = list(existing_res.urls)
        incoming_lines = [str(raw_url or "").strip() for raw_url in (urls or ()) if str(raw_url or "").strip()]
        incoming_res = normalize_and_dedupe_urls("\n".join(incoming_lines))

        seen = set(existing)
        added = []
        cross_dupes = 0
        for cleaned in incoming_res.urls:
            if cleaned in seen:
                cross_dupes += 1
            else:
                seen.add(cleaned)
                added.append(cleaned)

        extra_dupes = max(0, int(raw_count or 0) - len(incoming_res.urls)) if raw_count else 0
        removed_dupes = existing_res.removed_duplicates + incoming_res.removed_duplicates + cross_dupes + extra_dupes

        if added:
            self.url_text.setPlainText("\n".join(existing + added))
            self.log_box.appendPlainText(f"[INFO] {log_prefix} {len(added)} link(s) into the download box.")
        if removed_dupes > 0:
            self._show_inline_toast(
                t(
                    "home.cleaned_links_toast",
                    "Cleaned links · removed {count} duplicate(s)",
                    count=removed_dupes,
                )
            )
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

        self._tray_quit_act = QAction(t("tray.quit", "Quit AMEBA Studio"), self)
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
        if getattr(self, "_tray_menu", None) is not None:
            sync_widget_tree_palettes(self._tray_menu, resolved_theme)
        tray_icon = getattr(self, "_tray_icon", None)
        if tray_icon is None:
            return
        if not icon.isNull():
            tray_icon.setIcon(icon)
        if self._tray_state == "downloading":
            tip = t(
                "tray.status_downloading",
                "AMEBA Studio — Downloading ({active})",
                active=self._active_queue_count(),
            )
        elif self._tray_state == "error":
            tip = t("tray.status_error", "AMEBA Studio — Attention needed")
        else:
            tip = t("tray.status_idle", "AMEBA Studio — Idle")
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
                t("tray.hidden_title", "AMEBA Studio Running in Background"),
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
        self.set_active_page(0)
        if added and not self._preview_timer.isActive():
            self._schedule_preview()
        self.bring_to_front()
        return added

    def set_ameba_ipc_pipe(self, pipe_name: str | None) -> None:
        """Store the active SingleInstanceGuard IPC pipe/socket endpoint."""
        self._ameba_ipc_pipe = str(pipe_name).strip() or None if pipe_name else None

    def get_ameba_ipc_pipe(self) -> str | None:
        """Return the active AMEBA Studio IPC pipe/socket endpoint, if listening."""
        if self._ameba_ipc_pipe:
            return self._ameba_ipc_pipe
        app = QApplication.instance()
        if app is not None:
            raw = app.property("ameba_ipc_pipe")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def open_paths_in_converter(self, paths: list[str] | tuple[str, ...]) -> bool:
        """Handle inbound ``open_in_converter`` IPC requests cleanly (degrades if Converter disabled)."""
        host = getattr(self, "plugin_host", None)
        if host is not None:
            conv_rec = host.get_record("ameba.converter")
            if conv_rec is not None and not host.is_active("ameba.converter"):
                return False
        existing_paths: list[Path] = []
        for raw in paths or ():
            cleaned = str(raw or "").strip()
            if not cleaned:
                continue
            candidate = Path(cleaned)
            if candidate.exists():
                existing_paths.append(candidate)
        if not existing_paths:
            return False
        self.set_active_page(3)
        self.converter_widget.stage_files(existing_paths)
        self.bring_to_front()
        return True

    def _import_links_from_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import link list", "",
            "Supported link sources (*.txt *.m3u *.m3u8 *.csv *.url *.html *.htm *.json);;All files (*.*)",
        )
        if not path:
            return
        try:
            urls = extract_urls_from_file(Path(path))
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
        if not urls:
            QMessageBox.information(self, "No links found", "No http(s) links were found in that file.")
            return
        self._append_urls_to_box(urls)
        QMessageBox.information(self, "Links imported", f"{len(urls)} link(s) added to the download box.")

    def _import_bookmarks_html(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            t("menu.import_bookmarks", "Import browser bookmarks (.html)..."),
            "",
            "HTML Bookmarks (*.html *.htm);;All files (*.*)",
        )
        if not path:
            return
        try:
            urls = extract_urls_from_file(Path(path))
        except Exception as err:
            from ...services.errors import classify_error
            details = classify_error(err, context=path)
            self.log_box.appendPlainText(
                f"[ERROR] Failed to import bookmarks [{details.code}]: {details.simple_message}"
            )
            QMessageBox.warning(
                self,
                f"Import failed: {details.title}",
                f"[{details.code}] {details.simple_message}\n\n{details.recommendation}\n\n{details.raw_log}",
            )
            return
        if not urls:
            QMessageBox.information(self, "No links found", "No http(s) links were found in that bookmark file.")
            return
        self._append_urls_to_box(urls, log_prefix="Imported bookmark")
        QMessageBox.information(self, "Bookmarks imported", f"{len(urls)} link(s) imported from bookmarks.")

    def _import_links_from_clipboard(self):
        raw_clip = QApplication.clipboard().text()
        urls = self._extract_urls_from_text(raw_clip)
        if not urls:
            QMessageBox.information(self, "Clipboard empty", "No http(s) links were found on the clipboard.")
            return
        self._append_urls_to_box(urls, raw_count=len([u for u in (raw_clip or "").splitlines() if u.strip()]))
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
        self._flush_pending_progress()
        self._sleep_inhibitor.release("Active download queue")
        self.download_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self._queue_paused = False
        self._sync_pause_resume_button()
        self.queue_clear_btn.setEnabled(True)
        self.queue_recovery_btn.setEnabled(bool(self._failed_this_run) or failure_count > 0)
        self.log_box.appendPlainText(f"\n[FINISHED] Queue finished: {success_count} succeeded, {failure_count} failed.")
        total_failed = max(int(failure_count or 0), len(self._failed_this_run))
        self._sync_queue_retry_state(total_failed)
        if failure_count > 0 or self._failed_this_run:
            self.transfer_status.set_transfer_state(
                status=f"Status: Downloaded {success_count}; failed {total_failed}.",
                download_rate="0 B/s",
                upload_rate="0 B/s",
                transferred=getattr(self.transfer_status, "_last_transferred", "0 B"),
                eta="—",
                progress=0,
            )
            banner_msg = f"{total_failed} item(s) failed in this batch."
            if self._suppressed_error_alerts > 0:
                banner_msg += f" ({self._suppressed_error_alerts} alert modal(s) suppressed; all failures captured.)"
            self.recovery_banner_lbl.setText(banner_msg)
            self.recovery_banner.show()
            self._set_tray_state("error")
        else:
            self.recovery_banner.hide()
            self.transfer_status.set_transfer_state(
                status=f"Status: Downloaded {success_count}; no failures.",
                download_rate="0 B/s",
                upload_rate="0 B/s",
                transferred=getattr(self.transfer_status, "_last_transferred", "0 B"),
                eta="—",
                progress=100.0 if success_count > 0 else 0.0,
            )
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

        was_cancelled = bool(
            getattr(self, "_last_run_cancelled", False)
            or (getattr(self, "_download_worker", None) is not None and getattr(self._download_worker, "cancelled", False))
        )
        self._last_run_cancelled = False
        self._trigger_post_queue_action(success_count=success_count, cancelled=was_cancelled)

    def _trigger_post_queue_action(self, *, success_count: int, cancelled: bool) -> None:
        combo = getattr(self, "post_queue_action_combo", None)
        raw_action = (
            str(combo.currentData() or "none")
            if combo is not None
            else str(self._config.get("post_queue_action", "none"))
        )
        action = normalize_post_queue_action(raw_action)
        if not should_trigger_post_queue_action(action, cancelled=cancelled, completed_count=success_count):
            return

        # Reset immediately in UI & SettingsManager before executing or showing countdown.
        if combo is not None:
            with QSignalBlocker(combo):
                none_idx = combo.findData("none")
                combo.setCurrentIndex(none_idx if none_idx >= 0 else 0)
        self._config["post_queue_action"] = "none"
        if self._persist_settings and self._should_persist_history():
            mgr = getattr(self, "settings_manager", None) or settings_manager
            mgr.set("post_queue_action", "none")

        if action == "open_folder":
            folder = self.output_path.text().strip() or get_default_output_dir()
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as exc:
                logger.warning("Failed ensuring output directory %r before opening: %s", folder, exc)
            execute_power_action("open_folder", folder_path=folder)
            return

        if is_power_transition_action(action):
            dlg = PowerCountdownDialog(action, parent=self)
            self._active_power_dialog = dlg
            try:
                dlg.exec()
            finally:
                if getattr(self, "_active_power_dialog", None) is dlg:
                    self._active_power_dialog = None

    def _queue_error_alert(self, url, error_message):
        """Always record every failure and show classified alerts up to the modal cap."""
        is_cancelled = bool(
            getattr(self, "_last_run_cancelled", False)
            or (self._download_worker is not None and getattr(self._download_worker, "cancelled", False))
        )
        if is_cancelled:
            return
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
            self.set_active_page(1)
        elif result == ErrorAlertDialog.RESULT_FFMPEG_BROWSE:
            if hasattr(self, "advanced_drawer"):
                self.advanced_drawer.open_drawer(tab_index=2)
            if hasattr(self, "advanced_toggle"):
                self.advanced_toggle.setChecked(True)
            self._choose_ffmpeg_file()
        elif result == ErrorAlertDialog.RESULT_CHANGE_QUALITY:
            if hasattr(self, "content_scroll"):
                self.set_active_page(self.content_scroll)
            if hasattr(self, "quality_combo"):
                self.quality_combo.setFocus()

    def _on_error_alert_closed(self, result):
        self._active_error_alert = None
        self._handle_error_alert_action(result, source="download")
        QTimer.singleShot(0, self, self._show_next_error_alert)

    def _on_item_finished(self, url, succeeded, format_type, result=None):
        fingerprint = ""
        if self._download_worker is not None and succeeded:
            fingerprint = compute_settings_fingerprint(self._download_worker.settings)
        payload = result if isinstance(result, dict) else {}
        title = str(payload.get("title") or "")
        output_dir = str(payload.get("output_dir") or "")
        final_file = str(payload.get("final_file") or "")
        if succeeded and final_file:
            self._queue_final_files[url] = final_file
            row = self._queue_row_for_url(url)
            if row is not None and hasattr(self, "queue_table"):
                title_item = self.queue_table.item(row, 1)
                if title_item is not None:
                    title_item.setData(Qt.ItemDataRole.UserRole + 2, final_file)
        if succeeded:
            history_status = "Skipped" if payload.get("skipped") else "Completed"
        else:
            is_cancelled = bool(
                (payload.get("job") or {}).get("status") == "cancelled"
                or (self._download_worker is not None and self._download_worker.cancelled)
            )
            history_status = "Cancelled" if is_cancelled else "Failed"
        if self._should_persist_history():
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
            try:
                app.removeEventFilter(self)
            except RuntimeError:
                pass
            saved = getattr(self, "_saved_quit_on_last_window_closed", None)
            if saved is not None:
                app.setQuitOnLastWindowClosed(bool(saved))
                self._saved_quit_on_last_window_closed = None

        self._ghost_timer.stop()
        self._preview_timer.stop()
        flush_timer = getattr(self, "_progress_flush_timer", None)
        if flush_timer is not None:
            flush_timer.stop()
        sched_timer = getattr(self, "_scheduled_update_timer", None)
        if sched_timer is not None:
            sched_timer.stop()
        snap_timer = getattr(self, "_queue_snapshot_timer", None)
        if snap_timer is not None:
            snap_timer.stop()
        self._pending_error_alerts.clear()
        if self._active_error_alert is not None:
            try:
                self._active_error_alert.close()
            except Exception as exc:
                logger.debug("Could not close active error alert on shutdown: %s", exc)
            self._active_error_alert = None
        active_power_dlg = getattr(self, "_active_power_dialog", None)
        if active_power_dlg is not None:
            try:
                active_power_dlg.close()
            except Exception as exc:
                logger.debug("Could not close active power countdown dialog on shutdown: %s", exc)
            self._active_power_dialog = None

        for child_name in ("_account_widget", "_test_inbox_widget", "_converter_widget", "_images_widget", "_plugins_widget", "storage_deps_widget", "transfer_status"):
            child = getattr(self, child_name, None)
            if child and hasattr(child, "shutdown"):
                child.shutdown()
        for pid, dyn_widget in list(getattr(self, "_dynamic_plugin_pages", {}).items()):
            if dyn_widget is not None and _is_qt_valid(dyn_widget) and hasattr(dyn_widget, "shutdown"):
                try:
                    dyn_widget.shutdown()
                except Exception as exc:
                    logger.debug("Could not shut down dynamic plugin widget %s: %s", pid, exc)
        listener = getattr(self, "_plugin_host_listener", None)
        if listener is not None and getattr(self, "plugin_host", None) is not None:
            try:
                self.plugin_host.unsubscribe(listener)
            except Exception:
                pass
            self._plugin_host_listener = None
        watcher = getattr(self, "clipboard_watcher", None)
        if watcher is not None:
            try:
                watcher.stop()
            except Exception as exc:
                logger.debug("Could not stop clipboard watcher on shutdown: %s", exc)
        if getattr(self, "_cache_policy_connected", False) and self._cache_policy is not None:
            self._cache_policy_connected = False
            try:
                self._cache_policy.mode_changed.disconnect(self._on_cache_mode_changed)
            except (RuntimeError, TypeError):
                pass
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
        restore_banner = getattr(self, "queue_restore_banner", None)
        if restore_banner is not None and hasattr(restore_banner, "_disconnect_i18n"):
            restore_banner._disconnect_i18n()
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

        db = getattr(self, "archive_db", None)
        if db is not None:
            try:
                db.close()
            except Exception as exc:
                logger.debug("Failed closing archive DB during close: %s", exc)

        if getattr(self, "_owns_plugin_host", False) and getattr(self, "plugin_host", None) is not None:
            try:
                self.plugin_host.close()
            except Exception as exc:
                logger.debug("Failed closing plugin host during close: %s", exc)
        if getattr(self, "dep_manager", None) is not None:
            if get_active_dep_manager() is self.dep_manager:
                set_active_dep_manager(None)
        if getattr(self, "_owns_dep_manager", False) and getattr(self, "dep_manager", None) is not None:
            try:
                self.dep_manager.close()
            except Exception as exc:
                logger.debug("Failed closing dependency manager during close: %s", exc)
        priv_rt = getattr(self, "_private_runtime_dir", None)
        if priv_rt is not None:
            self._private_runtime_dir = None
            shutil.rmtree(priv_rt, ignore_errors=True)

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
        if getattr(self, "_cache_policy", None) is not None:
            try:
                self._cache_policy.cleanup()
            except Exception as exc:
                logger.debug("Cache policy cleanup failed during window close: %s", exc)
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
            if self._persist_settings and self._should_persist_history():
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
            if hasattr(self, "title_bar"):
                self.title_bar.set_current_theme_name(name)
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
        self.update_btn.setText("")
        self.update_btn.setToolTip(t("home.checking_updates", "Checking…"))
        self._update_fetch_worker = UpdateFetchWorker(self)
        self._update_fetch_worker.checked.connect(self._on_update_check_done)
        self._update_fetch_worker.failed.connect(self._on_update_check_failed)
        self._update_fetch_worker.finished.connect(self._on_update_check_finished)
        self._update_fetch_worker.start()

    def _on_update_check_finished(self):
        self.update_btn.setEnabled(True)
        self.update_btn.setText("")
        self.update_btn.setToolTip(t("home.update_btn", "Check for Updates"))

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
                subprocess.Popen([path], close_fds=True)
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
        box.setWindowTitle("Uninstall AMEBA Studio")
        box.setIcon(QMessageBox.Icon.Question)
        wipe = False
        if uninstaller:
            box.setText("Remove AMEBA Studio from this computer?")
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
        restart_args = list(sys.argv[1:]) if getattr(sys, "frozen", False) else list(sys.argv)
        QProcess.startDetached(sys.executable, restart_args)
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
        if hasattr(self, "lang_menu"):
            self.lang_menu.setTitle(t("menu.language", "Language"))

        # Actions
        if hasattr(self, "new_list_act"):
            self.new_list_act.setText(t("menu.new_list", "New link list"))
        if hasattr(self, "open_folder_act"):
            self.open_folder_act.setText(t("menu.open_folder", "Open save folder"))
        if hasattr(self, "import_file_act"):
            self.import_file_act.setText(t("menu.import_file", "Import link list from file..."))
        if hasattr(self, "import_bookmarks_act"):
            self.import_bookmarks_act.setText(t("menu.import_bookmarks", "Import browser bookmarks (.html)..."))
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
            self.audio_alerts_act.setText(
                _escape_qt_amp(t("settings.audio_alerts", "Audio Error & Completion Alerts"))
            )
        if hasattr(self, "minimize_to_tray_act"):
            self.minimize_to_tray_act.setText(t("menu.tray_mode_toggle", "Minimize to Tray on Close"))
        if hasattr(self, "tray_notifications_act"):
            self.tray_notifications_act.setText(t("menu.tray_notifications_toggle", "Tray Completion Notifications"))
        if hasattr(self, "prevent_sleep_act"):
            self.prevent_sleep_act.setText(t("menu.prevent_sleep_toggle", "Prevent System Sleep While Downloading"))
        if hasattr(self, "clipboard_watcher_act"):
            self.clipboard_watcher_act.setText(t("menu.clipboard_watcher", "Smart Clipboard Watcher"))
            self.clipboard_watcher_act.setToolTip(
                t("clipboard.indicator_tooltip", "Smart Clipboard Watcher active — monitoring copied media URLs")
            )
        if hasattr(self, "restart_act"):
            self.restart_act.setText(t("menu.restart", "Force restart application (reboot)"))
        if hasattr(self, "toggle_sidebar_act"):
            self.toggle_sidebar_act.setText(t("menu.toggle_sidebar", "Toggle sidebar"))
        if hasattr(self, "open_advanced_act"):
            self.open_advanced_act.setText(t("menu.open_advanced", "Advanced options..."))
        if hasattr(self, "download_plan_act"):
            self.download_plan_act.setText(
                _escape_qt_amp(t("menu.download_plan", "Download Plan & Raw CLI..."))
            )
        if hasattr(self, "command_palette_act"):
            self.command_palette_act.setText(t("menu.command_palette", "Command Palette..."))
        if hasattr(self, "focus_logs_act"):
            self.focus_logs_act.setText(t("menu.focus_logs", "Focus activity log"))
        if hasattr(self, "developer_mode_act"):
            self.developer_mode_act.setText(t("menu.developer_mode", "Developer Mode"))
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
            self.updates_act.setText(
                _escape_qt_amp(t("menu.updates", "Check for updates & dependencies..."))
            )
        if hasattr(self, "about_act"):
            self.about_act.setText(t("menu.about_app", "About AMEBA Studio"))
        if hasattr(self, "uninstall_act"):
            self.uninstall_act.setText(t("menu.uninstall_app", "Uninstall AMEBA Studio..."))
        if hasattr(self, "update_btn"):
            self.update_btn.setText("")
            tip = (
                t("home.update_btn", "Check for Updates")
                if self.update_btn.isEnabled()
                else t("home.checking_updates", "Checking…")
            )
            self.update_btn.setToolTip(tip)
            self.update_btn.setAccessibleName(t("home.update_btn", "Check for Updates"))
        self._sync_private_mode_ui()

        # Main Page Labels & Headers
        if hasattr(self, "url_card_title_lbl"):
            self.url_card_title_lbl.setText(t("home.url_card_title", "Media URLs"))
        if hasattr(self, "subtitle_lbl"):
            self.subtitle_lbl.setText(
                t("home.url_subtitle", "One URL per line — videos, audio, or playlists")
            )
        if hasattr(self, "paste_urls_btn"):
            self.paste_urls_btn.setText(t("home.paste_btn", "Paste"))
        if hasattr(self, "clear_urls_btn"):
            self.clear_urls_btn.setText(t("home.clear_btn", "Clear"))
        if hasattr(self, "url_text"):
            self.url_text.setPlaceholderText(t("home.url_placeholder", "https://www.youtube.com/watch?v=..."))
        if hasattr(self, "preview_title_lbl"):
            self.preview_title_lbl.setText(t("home.preview_title", "Video preview"))
        if hasattr(self, "prev_batch_btn"):
            self.prev_batch_btn.setText("")
            self.prev_batch_btn.setToolTip(t("preview.prev", "Show preview for previous link in batch."))
        if hasattr(self, "next_batch_btn"):
            self.next_batch_btn.setText("")
            self.next_batch_btn.setToolTip(t("preview.next", "Show preview for next link in batch."))
        if hasattr(self, "batch_counter_lbl"):
            self._update_batch_navigation()
        if hasattr(self, "download_thumbnail_btn"):
            self.download_thumbnail_btn.setText(t("preview.download_thumb_btn", "Download thumbnail (HQ)"))
        if hasattr(self, "pick_playlist_btn"):
            self.pick_playlist_btn.setText(t("preview.pick_items_btn", "Pick Items..."))
            self.pick_playlist_btn.setToolTip(
                t("preview.pick_items_tooltip", "Inspect playlist entries, filter Shorts, and pick specific items to queue.")
            )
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
        if hasattr(self, "options_title_lbl"):
            self.options_title_lbl.setText(t("home.options_title", "Download & Output"))
        if hasattr(self, "mode_lbl_widget"):
            self.mode_lbl_widget.setText(_strip_trailing_colon(t("home.mode_label", "Mode")))
        if hasattr(self, "preset_lbl_widget"):
            self.preset_lbl_widget.setText(_strip_trailing_colon(t("home.preset_lbl", "Preset")))
        if hasattr(self, "preset_combo"):
            self.preset_combo.setToolTip(
                t("presets.combo_tooltip", "Apply a Smart or Creator preset, or manage custom profiles.")
            )
            self._rebuild_preset_combo()
        if hasattr(self, "video_radio"):
            self.video_radio.setText(t("home.video_radio", "Video"))
        if hasattr(self, "audio_radio"):
            self.audio_radio.setText(t("home.audio_radio", "Audio"))
        if hasattr(self, "quality_lbl_widget"):
            self.quality_lbl_widget.setText(_strip_trailing_colon(t("home.quality_lbl", "Quality")))
        if hasattr(self, "save_as_lbl_widget"):
            self.save_as_lbl_widget.setText(_strip_trailing_colon(t("home.save_as_lbl", "Save as")))
        if hasattr(self, "single_only_title_lbl"):
            self.single_only_title_lbl.setText(t("home.single_video_short", "Single video only"))
        if hasattr(self, "single_only_desc_lbl"):
            self.single_only_desc_lbl.setText(
                t("home.single_video_desc", "Ignore playlist parameters in pasted URLs")
            )
        if hasattr(self, "single_only_check"):
            self.single_only_check.setAccessibleName(t("home.single_video_short", "Single video only"))
        if hasattr(self, "save_to_lbl_widget"):
            self.save_to_lbl_widget.setText(_strip_trailing_colon(t("home.save_to_lbl", "Save to")))
        if hasattr(self, "browse_button"):
            self.browse_button.setText(t("settings.browse", "Browse…"))
        self._update_options_summary()

        # Advanced Drawer & Cards
        if hasattr(self, "advanced_drawer") and hasattr(self.advanced_drawer, "retranslate_ui"):
            self.advanced_drawer.retranslate_ui()
        self._update_advanced_override_indicators()
        if hasattr(self, "advanced_toggle"):
            self.advanced_toggle.setToolTip(t("home.advanced_options", "Advanced download & conversion options"))
        if hasattr(self, "ffmpeg_box"):
            self.ffmpeg_box.setTitle(_escape_qt_amp(t("advanced.ffmpeg_group", "FFmpeg & FFprobe location")))
        if hasattr(self, "ffmpeg_browse_btn"):
            self.ffmpeg_browse_btn.setText(t("settings.browse", "Browse…"))
        if hasattr(self, "ffmpeg_status_label"):
            self._update_ffmpeg_status_label()
        if hasattr(self, "lib_box"):
            self.lib_box.setTitle(_escape_qt_amp(t("drawer.lib_card_title", "yt-dlp & Core Libraries")))
        if hasattr(self, "lib_desc_lbl"):
            self.lib_desc_lbl.setText(t("drawer.lib_card_desc", "Check for extractor and downloader dependency updates"))
        if hasattr(self, "auth_box"):
            self.auth_box.setTitle(_escape_qt_amp(t("drawer.auth_net_section", "Authentication & Network")))
        if hasattr(self, "subtitles_box"):
            self.subtitles_box.setTitle(_escape_qt_amp(t("drawer.subtitles_section", "Subtitles & Captions")))
        if hasattr(self, "meta_box"):
            self.meta_box.setTitle(_escape_qt_amp(t("drawer.meta_format_section", "Metadata & Format")))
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
        if hasattr(self, "max_concurrent_lbl"):
            self.max_concurrent_lbl.setText(t("advanced.max_concurrent", "Concurrent downloads (1–8):"))
        if hasattr(self, "max_concurrent_spin"):
            self.max_concurrent_spin.setToolTip(
                t("advanced.max_concurrent_tooltip", "Maximum simultaneous downloads (1–8). Per-host cap remains 2.")
            )
        if hasattr(self, "speed_limit_lbl"):
            self.speed_limit_lbl.setText(t("advanced.speed_limit", "Speed limit:"))
        if hasattr(self, "speed_limit_combo") and self.speed_limit_combo.count() >= 6:
            self.speed_limit_combo.setItemText(0, t("advanced.speed_unlimited", "Unlimited"))
            self.speed_limit_combo.setItemText(1, t("advanced.speed_1m", "1 MB/s"))
            self.speed_limit_combo.setItemText(2, t("advanced.speed_2m", "2 MB/s"))
            self.speed_limit_combo.setItemText(3, t("advanced.speed_5m", "5 MB/s"))
            self.speed_limit_combo.setItemText(4, t("advanced.speed_10m", "10 MB/s"))
            self.speed_limit_combo.setItemText(5, t("advanced.speed_custom", "Custom KB/s"))
            self.speed_limit_combo.setToolTip(
                t("advanced.speed_limit_tooltip", "Limit combined download bandwidth across active workers.")
            )
        if hasattr(self, "speed_limit_custom_spin"):
            self.speed_limit_custom_spin.setToolTip(
                t("advanced.speed_custom_tooltip", "Custom combined bandwidth limit in KB/s.")
            )
        if hasattr(self, "batch_pacing_lbl"):
            self.batch_pacing_lbl.setText(t("advanced.batch_pacing", "Batch pacing:"))
        if hasattr(self, "batch_pacing_combo") and self.batch_pacing_combo.count() >= 3:
            self.batch_pacing_combo.setItemText(0, t("advanced.batch_pacing_auto", "Auto (Recommended)"))
            self.batch_pacing_combo.setItemText(1, t("advanced.batch_pacing_gentle", "Gentle (Extra anti-429)"))
            self.batch_pacing_combo.setItemText(2, t("advanced.batch_pacing_off", "Off"))
            self.batch_pacing_combo.setToolTip(
                t(
                    "advanced.batch_pacing_tooltip",
                    "Automatically space out large per-domain batches and cool down on HTTP 429 rate limits.",
                )
            )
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
        if hasattr(self, "duplicate_policy_lbl"):
            self.duplicate_policy_lbl.setText(t("advanced.duplicate_policy", "Duplicate handling:"))
        if hasattr(self, "duplicate_policy_combo") and self.duplicate_policy_combo.count() >= 4:
            self.duplicate_policy_combo.setItemText(0, t("advanced.duplicate_skip", "Skip existing"))
            self.duplicate_policy_combo.setItemText(1, t("advanced.duplicate_better_only", "Better quality only"))
            self.duplicate_policy_combo.setItemText(2, t("advanced.duplicate_rename", "Auto-rename"))
            self.duplicate_policy_combo.setItemText(3, t("advanced.duplicate_overwrite", "Overwrite"))
        if hasattr(self, "shorts_filter_lbl"):
            self.shorts_filter_lbl.setText(t("advanced.shorts_filter", "Shorts filter:"))
        if hasattr(self, "shorts_filter_combo") and self.shorts_filter_combo.count() >= 3:
            self.shorts_filter_combo.setItemText(0, t("advanced.shorts_all", "Include all"))
            self.shorts_filter_combo.setItemText(1, t("advanced.shorts_exclude", "Exclude Shorts"))
            self.shorts_filter_combo.setItemText(2, t("advanced.shorts_only", "Shorts only"))
            self.shorts_filter_combo.setToolTip(
                t(
                    "advanced.shorts_filter_tooltip",
                    "Filter out or isolate YouTube Shorts, TikToks, and Reels when expanding playlists.",
                )
            )
        if hasattr(self, "sponsorblock_box"):
            self.sponsorblock_box.setTitle(_escape_qt_amp(t("advanced.sponsorblock_group", "SponsorBlock")))
        if hasattr(self, "sponsorblock_mode_lbl"):
            self.sponsorblock_mode_lbl.setText(t("advanced.sponsorblock_mode", "Mode:"))
        if hasattr(self, "sponsorblock_mode_combo") and self.sponsorblock_mode_combo.count() >= 3:
            self.sponsorblock_mode_combo.setItemText(0, t("advanced.sb_mode_off", "Off"))
            self.sponsorblock_mode_combo.setItemText(1, t("advanced.sb_mode_mark", "Mark as Chapters"))
            self.sponsorblock_mode_combo.setItemText(2, t("advanced.sb_mode_remove", "Remove / Cut Segments"))
        for cat_key, i18n_key, default_lbl in _SPONSORBLOCK_CATEGORY_SPECS:
            cb = getattr(self, "sponsorblock_category_checks", {}).get(cat_key)
            if cb is not None:
                cb.setText(t(i18n_key, default_lbl))
        if hasattr(self, "conv_box"):
            self.conv_box.setTitle(_escape_qt_amp(t("advanced.conversion_group", "Local conversion settings")))
        if hasattr(self, "force_reencode_title_lbl"):
            self.force_reencode_title_lbl.setText(t("drawer.force_reencode_title", "Force Re-Encode"))
        if hasattr(self, "force_reencode_desc_lbl"):
            self.force_reencode_desc_lbl.setText(
                t("drawer.force_reencode_desc", "Transcode media with the codec & bitrate rules below")
            )
        if hasattr(self, "force_reencode_check"):
            self.force_reencode_check.setAccessibleName(t("drawer.force_reencode_title", "Force Re-Encode"))
            self.force_reencode_check.setToolTip(
                t("drawer.force_reencode_desc", "Transcode media with the codec & bitrate rules below")
            )
        if hasattr(self, "open_plan_cli_btn"):
            self.open_plan_cli_btn.setText(
                _escape_qt_amp(t("menu.download_plan", "Download Plan & Raw CLI..."))
            )
            self.open_plan_cli_btn.setToolTip(
                t("plan.pill_tooltip_hint", "Click to inspect Download Plan & yt-dlp CLI command")
            )
        if hasattr(self, "trim_box"):
            self.trim_box.setTitle(_escape_qt_amp(t("drawer.trim_naming_section", "Trim & File Naming")))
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
            self.clip_start_lbl.setText(t("drawer.start_time", "Start Time"))
        if hasattr(self, "clip_end_lbl"):
            self.clip_end_lbl.setText(t("drawer.end_time", "End Time"))
        if hasattr(self, "pattern_lbl"):
            self.pattern_lbl.setText(t("advanced.pattern_lbl", "Filename pattern (optional):"))
        if hasattr(self, "pattern_preset_combo") and self.pattern_preset_combo.count() > 0:
            self.pattern_preset_combo.setItemText(0, t("drawer.preset_templates", "Quick Templates"))
        if hasattr(self, "embed_chapters_check"):
            self.embed_chapters_check.setText(t("advanced.embed_chapters", "Embed chapters"))
        if hasattr(self, "split_chapters_check"):
            self.split_chapters_check.setText(
                t("advanced.split_chapters", "Split into separate files by chapter")
            )
        if hasattr(self, "clean_sidecars_check"):
            self.clean_sidecars_check.setText(t("advanced.clean_sidecars", "Clean temporary sidecar files after conversion"))
        if hasattr(self, "clipboard_watcher"):
            self.clipboard_watcher.retranslate_ui()
        if hasattr(self, "transfer_status") and hasattr(self.transfer_status, "_sync_clipboard_indicator"):
            self.transfer_status._sync_clipboard_indicator()

        # Bottom Actions & Lower Dock
        if hasattr(self, "download_button"):
            self.download_button.setText(t("home.download_btn", "Start Download Queue"))
        if hasattr(self, "pause_resume_button"):
            self.pause_resume_button.setText(
                t("home.resume_btn", "Resume")
                if getattr(self, "_queue_paused", False)
                else t("home.pause_btn", "Pause")
            )
            self.pause_resume_button.setToolTip(
                t("home.pause_resume_tooltip", "Pause or resume active downloads without discarding partial files.")
            )
        if hasattr(self, "cancel_button"):
            self.cancel_button.setText(t("home.cancel_btn", "Cancel"))
        if hasattr(self, "post_queue_lbl"):
            self.post_queue_lbl.setText(_strip_trailing_colon(t("queue.after_queue_lbl", "After queue")))
        if hasattr(self, "post_queue_action_combo") and self.post_queue_action_combo.count() >= 5:
            self.post_queue_action_combo.setItemText(0, t("queue.after_none", "Do nothing"))
            self.post_queue_action_combo.setItemText(1, t("queue.after_open_folder", "Open folder"))
            self.post_queue_action_combo.setItemText(2, t("queue.after_sleep", "Sleep PC"))
            self.post_queue_action_combo.setItemText(3, t("queue.after_hibernate", "Hibernate PC"))
            self.post_queue_action_combo.setItemText(4, t("queue.after_shutdown", "Shut down PC"))
            self.post_queue_action_combo.setToolTip(
                t("queue.after_queue_tooltip", "Action to run automatically after all queued downloads finish.")
            )
        if hasattr(self, "open_folder_button"):
            self.open_folder_button.setText(t("home.open_folder_btn", "Open Folder"))
            self.open_folder_button.setToolTip(t("home.open_folder_tooltip", "Open Save Folder"))
            self.open_folder_button.setAccessibleName(t("home.open_folder_tooltip", "Open Save Folder"))
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.set_tab_labels(
                t("home.queue_title", "Download Queue"),
                t("home.log_title", "Log Stream"),
            )
            self.queue_log_panel.retranslate_ui()
        if hasattr(self, "queue_recovery_btn"):
            self.queue_recovery_btn.setText(t("home.queue_recovery_btn", "Recovery Report"))
        if hasattr(self, "queue_retry_btn"):
            self.queue_retry_btn.setText(t("home.queue_retry_btn", "Retry Failed"))
        if hasattr(self, "queue_clear_btn"):
            self.queue_clear_btn.setText(t("home.queue_clear_btn", "Clear Queue"))
        if hasattr(self, "queue_empty_title_lbl"):
            self.queue_empty_title_lbl.setText(t("home.queue_empty_title", "Queue is empty"))
        if hasattr(self, "queue_empty_hint_lbl"):
            self.queue_empty_hint_lbl.setText(
                t("home.queue_empty_hint", "Paste one or more links above and click Start Download Queue")
            )
        self._update_dock_counts()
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
        if hasattr(self, "queue_restore_banner") and hasattr(self.queue_restore_banner, "retranslate_ui"):
            self.queue_restore_banner.retranslate_ui()

        current_idx = self.page_stack.currentIndex() if hasattr(self, "page_stack") else 0
        app_dir = QApplication.instance().layoutDirection() if QApplication.instance() is not None else None
        for page_idx, page_widget in self._mounted_lazy_pages():
            if page_widget is None:
                continue
            if page_idx == current_idx:
                if app_dir is not None:
                    page_widget.setLayoutDirection(app_dir)
                if hasattr(page_widget, "retranslate_ui"):
                    page_widget.retranslate_ui()
                self._dirty_locale_pages.discard(page_idx)
            else:
                self._dirty_locale_pages.add(page_idx)

        # Navigation Rail & Adapter Tabs
        if hasattr(self, "nav_rail") and hasattr(self, "plugin_host"):
            for pid in list(getattr(self, "_dynamic_plugin_pages", {}).keys()):
                manifest = self.plugin_host.get_manifest(pid)
                if manifest is not None:
                    self.nav_rail.update_plugin_tab_title(pid, _localized_plugin_title(manifest))
        if hasattr(self, "nav_rail") and hasattr(self.nav_rail, "retranslate_ui"):
            self.nav_rail.retranslate_ui()
        if hasattr(self, "main_tab_widget"):
            self.main_tab_widget.setTabText(0, self._tab_label(t("nav.home", "Downloader Queue")))
            self.main_tab_widget.setTabText(1, self._tab_label(t("nav.auth", "Account Sessions")))
            if self.main_tab_widget.count() > 2:
                self.main_tab_widget.setTabText(2, self._tab_label(t("nav.mailpit", "Local Test Inbox (Mailpit)")))
            if self.main_tab_widget.count() > 3:
                self.main_tab_widget.setTabText(3, self._tab_label(t("nav.converter", "Converter")))
            if self.main_tab_widget.count() > 4:
                self.main_tab_widget.setTabText(4, self._tab_label(t("nav.images", "Images")))
            if self.main_tab_widget.count() > 5:
                self.main_tab_widget.setTabText(5, self._tab_label(t("plugins.nav_label", "Plugins")))
        if hasattr(self, "storage_deps_box"):
            self.storage_deps_box.setTitle(
                _escape_qt_amp(t("plugins.storage_deps_title", "Storage & Dependencies"))
            )
        if hasattr(self, "storage_deps_widget"):
            self.storage_deps_widget.retranslate_ui()

        # System Tray Menu & Tooltip
        if hasattr(self, "_tray_cancel_act"):
            self._tray_cancel_act.setText(t("tray.cancel_queue", "Cancel Active Queue"))
        if hasattr(self, "_tray_open_folder_act"):
            self._tray_open_folder_act.setText(t("tray.open_folder", "Open Save Folder"))
        if hasattr(self, "_tray_quit_act"):
            self._tray_quit_act.setText(t("tray.quit", "Quit AMEBA Studio"))
        self._sync_tray_menu_state()
        self._refresh_tray_appearance()

