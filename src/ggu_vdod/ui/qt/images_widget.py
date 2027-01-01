"""Raw & High-Resolution Image & Gallery Downloader workspace widget."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import logging
from pathlib import Path
import re
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import uuid

from PySide6.QtCore import (
    QByteArray,
    QEvent,
    QObject,
    QRunnable,
    QSignalBlocker,
    QSize,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFontMetrics,
    QPainter,
    QPixmap,
    QPixmapCache,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedLayout,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as _is_qt_valid

from ...config.paths import get_default_output_dir
from ...core.ingest import extract_urls_from_text
from ...services.i18n import t
from .controls import AnimatedToggleSwitch
from .icons import themed_icon
from .queue_log_panel import QueueAndLogPanel
from .widgets import detach_running_worker
from .theme import (
    _blend_hex,
    _contrast_ratio,
    app_font_tokens,
    is_applying_theme,
    normalize_theme,
    sync_widget_tree_palettes,
    theme_palette_tokens,
)

logger = logging.getLogger(__name__)

_MAX_RAM_THUMBNAILS = 256

_SAMPLE_IMAGE_URLS: tuple[str, ...] = (
    "https://upload.wikimedia.org/wikipedia/commons/thumb/4/47/PNG_transparency_demonstration_1.png/800px-PNG_transparency_demonstration_1.png",
    "https://pbs.twimg.com/media/F9sampleExample?format=jpg&name=small",
    "https://images.unsplash.com/photo-1506744038136-46273834b3fb",
)

_ENGINE_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("auto", "images.engine_auto", "Auto (Recommended)"),
    ("gallery_dl", "images.engine_gallery_dl", "Gallery Extractor"),
    ("smart_scrape", "images.engine_smart_scrape", "Web & CDN Un-Resizer"),
    ("yt_dlp", "images.engine_yt_dlp", "Cover & Thumbnails"),
)

_LEGACY_ENGINE_TEXTS: frozenset[str] = frozenset({
    "Auto (Tier 1 -> 2 -> 3)",
    "Tier 1: gallery-dl",
    "Tier 2: Smart Scrape + CDN",
    "Tier 3: yt-dlp Thumbnails",
})

_SAVE_AS_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("original", "images.save_original", "Original (Raw)"),
    ("png", "images.save_png", "PNG"),
    ("jpg", "images.save_jpg", "JPG"),
    ("webp", "images.save_webp", "WEBP"),
    ("avif", "images.save_avif", "AVIF"),
    ("tiff", "images.save_tiff", "TIFF"),
    ("bmp", "images.save_bmp", "BMP"),
    ("gif", "images.save_gif", "GIF"),
    ("ico", "images.save_ico", "ICO"),
)

_MIN_RES_CHOICES: tuple[tuple[str, str, str], ...] = (
    ("any", "images.res_any", "All"),
    ("800", "images.res_800px", ">= 800px"),
    ("1920", "images.res_1920px", ">= 1920px"),
    ("3840", "images.res_3840px", ">= 3840px"),
)

_FOLDER_STRUCTURES: tuple[tuple[str, str, str], ...] = (
    ("flat", "images.folder_flat", "Flat (Single folder)"),
    ("gallery", "images.folder_gallery", "By Gallery / Title"),
    ("domain", "images.folder_domain", "By Source Domain"),
)

_STREAM_COUNTS: tuple[int, ...] = (1, 2, 4, 6, 8)


def _resolve_cache_policy():
    """Return ``(CacheMode, CachePolicyManager)`` when ``core.cache_policy`` is available."""
    try:
        from ...core.cache_policy import CacheMode, get_cache_policy

        return CacheMode, get_cache_policy()
    except ImportError:
        return None, None


@dataclass(slots=True)
class _FallbackImageAsset:
    """Minimal fallback asset container when ``ggu_vdod.image_downloader`` is unavailable."""

    url: str
    original_url: str = ""
    source_url: str = ""
    title: str = ""
    filename: str = ""
    ext: str = ""
    width: int = 0
    height: int = 0
    size_bytes: int = 0
    thumbnail_url: str = ""
    domain: str = ""
    gallery_name: str = ""
    engine: str = "smart_scrape"
    tier: int = 2
    selected: bool = True
    asset_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    headers: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def resolution_label(self) -> str:
        if self.width > 0 and self.height > 0:
            return f"{self.width}x{self.height}"
        return ""

    @property
    def display_name(self) -> str:
        if self.filename:
            return self.filename
        parsed = urllib.parse.urlparse(self.url)
        tail = Path(parsed.path).name
        return tail or self.title or self.url


@dataclass(slots=True)
class _FallbackImageDownloadOptions:
    """Minimal fallback options container when ``ggu_vdod.image_downloader`` is unavailable."""

    output_dir: str = ""
    engine: str = "auto"
    save_as: str = "original"
    min_resolution: str = "any"
    folder_structure: str = "flat"
    parallel_streams: int = 4
    strip_exif: bool = False
    dedupe_sha256: bool = True
    probe_head: bool = True
    upgrade_cdn_urls: bool = True
    include_raw: bool = True
    cookies_file: str = ""
    cookies_browser: str = ""
    user_agent: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 30.0
    max_assets_per_url: int = 200
    image_quality: int = 92
    verify_ssl: bool = True


def _load_image_downloader_api() -> dict[str, object]:
    """Lazily load ``ggu_vdod.image_downloader`` symbols if installed/merged."""
    try:
        from ... import image_downloader as mod

        return {
            "available": True,
            "ImageAsset": getattr(mod, "ImageAsset", _FallbackImageAsset),
            "ImageDownloadOptions": getattr(mod, "ImageDownloadOptions", _FallbackImageDownloadOptions),
            "ImageJobResult": getattr(mod, "ImageJobResult", None),
            "extract_images": getattr(mod, "extract_images", None),
            "detect_image_engines": getattr(mod, "detect_image_engines", None),
            "ImageDownloader": getattr(mod, "ImageDownloader", None),
            "postprocess_image": getattr(mod, "postprocess_image", None),
            "clear_private_session_state": getattr(mod, "clear_private_session_state", None),
        }
    except ImportError:
        return {
            "available": False,
            "ImageAsset": _FallbackImageAsset,
            "ImageDownloadOptions": _FallbackImageDownloadOptions,
            "ImageJobResult": None,
            "extract_images": None,
            "detect_image_engines": None,
            "ImageDownloader": None,
            "postprocess_image": None,
            "clear_private_session_state": None,
        }


def _format_bytes(size_bytes: int) -> str:
    size = max(0, int(size_bytes or 0))
    if size <= 0:
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024.0:.1f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024.0 * 1024.0):.1f} MB"
    return f"{size / (1024.0 * 1024.0 * 1024.0):.2f} GB"


def _asset_key(asset: object) -> str:
    aid = str(getattr(asset, "asset_id", "") or "").strip()
    if aid:
        return aid
    return str(getattr(asset, "url", "") or id(asset))


def _asset_filename(asset: object) -> str:
    disp = getattr(asset, "display_name", "")
    if disp:
        return str(disp)
    fn = str(getattr(asset, "filename", "") or "").strip()
    if fn:
        return fn
    url = str(getattr(asset, "url", "") or "")
    tail = Path(urllib.parse.urlparse(url).path).name
    return tail or url or "image"


def _asset_ext(asset: object) -> str:
    ext = str(getattr(asset, "ext", "") or "").strip().lstrip(".").upper()
    if ext:
        return ext
    name = _asset_filename(asset)
    suf = Path(name).suffix.lstrip(".").upper()
    if suf and len(suf) <= 6:
        return suf
    return "IMG"


def _asset_domain(asset: object) -> str:
    dom = str(getattr(asset, "domain", "") or "").strip()
    if dom:
        return dom
    src = str(getattr(asset, "source_url", "") or getattr(asset, "url", "") or "")
    return urllib.parse.urlparse(src).netloc or "web"


def _asset_resolution(asset: object) -> str:
    lbl = str(getattr(asset, "resolution_label", "") or "").strip()
    if lbl:
        return lbl
    w = int(getattr(asset, "width", 0) or 0)
    h = int(getattr(asset, "height", 0) or 0)
    if w > 0 and h > 0:
        return f"{w}x{h}"
    return "—"


def _parse_min_res_px(value: object) -> int:
    raw = str(value or "").strip().lower()
    if not raw or raw in {"any", "all", "none", "0"}:
        return 0
    mapping = {"720p": 720, "1080p": 1920, "1440p": 2560, "2160p": 3840, "4k": 3840}
    if raw in mapping:
        return mapping[raw]
    m = re.search(r"(\d{2,5})", raw)
    return max(0, int(m.group(1))) if m else 0


def _asset_matches_min_res(asset: object, min_px: int) -> bool:
    if min_px <= 0:
        return True
    w = int(getattr(asset, "width", 0) or 0)
    h = int(getattr(asset, "height", 0) or 0)
    if w <= 0 and h <= 0:
        return True
    return max(w, h) >= min_px


def _extract_exif_summary(asset: object, raw_bytes: bytes | None = None) -> str:
    explicit = str(getattr(asset, "exif_summary", "") or "").strip()
    if explicit:
        return explicit
    meta = getattr(asset, "metadata", None)
    if isinstance(meta, dict):
        parts: list[str] = []
        for k in ("exif_summary", "color_space", "mode", "camera", "model", "icc_profile"):
            val = meta.get(k)
            if val:
                parts.append(f"{k}: {val}" if k not in ("exif_summary", "color_space") else str(val))
        if parts:
            return " · ".join(parts[:3])
    if raw_bytes:
        try:
            import io
            from PIL import Image

            with Image.open(io.BytesIO(raw_bytes)) as im:
                bits: list[str] = []
                if im.mode:
                    bits.append(f"Color {im.mode}")
                if im.info.get("icc_profile"):
                    bits.append("ICC Profile")
                exif = im.getexif() if hasattr(im, "getexif") else None
                if exif and len(exif) > 0:
                    bits.append(f"EXIF ({len(exif)} tags)")
                else:
                    bits.append("No EXIF")
                return " · ".join(bits)
        except Exception:
            pass
    return ""


def _reveal_path_in_explorer(path: Path) -> None:
    """Open the system file manager highlighting *path* or its parent folder."""
    target = Path(path)
    if sys.platform == "win32" and target.is_file():
        try:
            subprocess.Popen(
                ["explorer", "/select,", str(target)],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return
        except Exception as exc:
            logger.debug("Explorer /select failed for %s: %s", target, exc)

    folder = target.parent if target.parent.exists() else target
    if folder.exists():
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def _pixmap_from_bytes(raw_bytes: bytes) -> QPixmap:
    if not raw_bytes:
        return QPixmap()
    pm = QPixmap()
    if pm.loadFromData(QByteArray(raw_bytes)):
        return pm
    # Fallback SVG rendering when direct raster decoding fails
    try:
        from PySide6.QtSvg import QSvgRenderer

        renderer = QSvgRenderer(QByteArray(raw_bytes))
        if renderer.isValid():
            out = QPixmap(320, 200)
            out.fill(Qt.GlobalColor.transparent)
            painter = QPainter(out)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            renderer.render(painter)
            painter.end()
            return out
    except Exception:
        pass
    return QPixmap()


def _parse_input_urls(raw_text: str) -> list[str]:
    extracted = extract_urls_from_text(raw_text or "")
    if extracted:
        return extracted
    urls: list[str] = []
    seen: set[str] = set()
    for line in str(raw_text or "").splitlines():
        cand = line.strip()
        if not cand or cand in seen:
            continue
        if cand.startswith(("http://", "https://", "file://")):
            seen.add(cand)
            urls.append(cand)
    return urls


class _ThumbnailSignals(QObject):
    ready = Signal(str, str, bytes)
    failed = Signal(str, str)


class _ThumbnailFetchRunnable(QRunnable):
    """Fetch preview image bytes off the UI thread using ImageDownloader."""

    def __init__(
        self,
        asset_id: str,
        thumb_url: str,
        headers: dict[str, str] | None,
        options: object,
        cancel_event: threading.Event,
        parent: QObject | None = None,
    ) -> None:
        super().__init__()
        self.asset_id = asset_id
        self.thumb_url = thumb_url
        self.headers = dict(headers or {})
        self.options = options
        self.cancel_event = cancel_event
        self.signals = _ThumbnailSignals(parent)

    def run(self) -> None:
        if self.cancel_event.is_set() or not self.thumb_url:
            return
        try:
            api = _load_image_downloader_api()
            downloader_cls = api.get("ImageDownloader")
            raw_bytes: bytes | None = None
            if downloader_cls is not None:
                dl = downloader_cls(self.options, cancel_event=self.cancel_event)
                if hasattr(dl, "fetch_thumbnail_sync"):
                    raw_bytes = dl.fetch_thumbnail_sync(
                        self.thumb_url,
                        headers=self.headers or None,
                    )
            if raw_bytes is None and not self.cancel_event.is_set():
                # Lightweight direct fallback if backend class wasn't loaded
                parsed = urllib.parse.urlparse(self.thumb_url)
                if parsed.scheme == "file":
                    local_path = Path(urllib.request.url2pathname(parsed.path))
                    if local_path.is_file():
                        raw_bytes = local_path.read_bytes()
            if self.cancel_event.is_set():
                return
            if not _is_qt_valid(self.signals):
                return
            if raw_bytes:
                self.signals.ready.emit(self.asset_id, self.thumb_url, bytes(raw_bytes))
            else:
                self.signals.failed.emit(self.asset_id, "empty")
        except Exception as exc:
            try:
                if _is_qt_valid(self.signals):
                    self.signals.failed.emit(self.asset_id, str(exc))
            except RuntimeError:
                pass
        finally:
            try:
                if _is_qt_valid(self.signals):
                    self.signals.deleteLater()
            except RuntimeError:
                pass


class _ImageScanWorker(QThread):
    """Run 3-tier image & gallery extraction off the UI thread."""

    assets_ready = Signal(list, str)
    log_emitted = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        urls: list[str],
        options: object,
        cancel_event: threading.Event,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.urls = list(urls)
        self.options = options
        self.cancel_event = cancel_event

    def run(self) -> None:
        try:
            api = _load_image_downloader_api()
            extract_fn = api.get("extract_images")
            if extract_fn is None:
                raise RuntimeError("Image extractor backend is not loaded yet.")
            assets = extract_fn(
                self.urls,
                options=self.options,
                cancel_event=self.cancel_event,
                log_cb=self.log_emitted.emit,
            )
            asset_list = list(assets or [])
            tier_label = self._summarize_tier(asset_list)
            self.assets_ready.emit(asset_list, tier_label)
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)

    @staticmethod
    def _summarize_tier(assets: list[object]) -> str:
        if not assets:
            return ""
        tiers = {int(getattr(a, "tier", 2) or 2) for a in assets}
        if 1 in tiers:
            return "Tier 1 · gallery-dl"
        if 2 in tiers:
            return "Tier 2 · Smart Scrape"
        if 3 in tiers:
            return "Tier 3 · yt-dlp"
        return "Discovered"


class _ImageDownloadWorker(QThread):
    """Run concurrent HTTP/2 image downloads and postprocessing off the UI thread."""

    item_progress = Signal(str, int, int)
    item_status = Signal(str, str, str)
    item_done = Signal(object)
    log_emitted = Signal(str)
    batch_finished = Signal(list)
    failed = Signal(str)

    def __init__(
        self,
        assets: list[object],
        options: object,
        cancel_event: threading.Event,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.assets = list(assets)
        self.options = options
        self.cancel_event = cancel_event
        self._downloader = None
        self._lock = threading.Lock()

    def pause(self) -> None:
        with self._lock:
            if self._downloader is not None and hasattr(self._downloader, "pause"):
                self._downloader.pause()

    def resume(self) -> None:
        with self._lock:
            if self._downloader is not None and hasattr(self._downloader, "resume"):
                self._downloader.resume()

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._lock:
            if self._downloader is not None and hasattr(self._downloader, "cancel"):
                self._downloader.cancel()

    def run(self) -> None:
        try:
            api = _load_image_downloader_api()
            downloader_cls = api.get("ImageDownloader")
            if downloader_cls is None:
                raise RuntimeError("Image downloader backend is not loaded yet.")

            def _on_progress(asset, done, total):
                self.item_progress.emit(
                    _asset_key(asset),
                    int(done or 0),
                    int(total or 0),
                )

            def _on_status(asset, status, detail):
                self.item_status.emit(
                    _asset_key(asset),
                    str(status or ""),
                    str(detail or ""),
                )

            def _on_log(msg):
                self.log_emitted.emit(str(msg))

            def _on_item_done(res):
                self.item_done.emit(res)

            downloader = downloader_cls(
                self.options,
                on_progress=_on_progress,
                on_status=_on_status,
                on_log=_on_log,
                on_item_done=_on_item_done,
                cancel_event=self.cancel_event,
            )
            with self._lock:
                self._downloader = downloader
            results = downloader.download_all_sync(self.assets, options=self.options)
            self.batch_finished.emit(list(results or []))
        except Exception as exc:
            self.failed.emit(str(exc) or type(exc).__name__)


class _ImageZoomDialog(QDialog):
    """Modal zoom inspection dialog displaying full-res image preview and metadata."""

    def __init__(
        self,
        asset: object,
        pixmap: QPixmap | None,
        options: object,
        thread_pool: QThreadPool,
        cancel_event: threading.Event,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.asset = asset
        self._pixmap = pixmap if pixmap is not None and not pixmap.isNull() else None
        self._options = options
        self._pool = thread_pool
        self._cancel_event = cancel_event
        self._dialog_cancel_event = threading.Event()

        self.setWindowTitle(t("images.zoom_title", "Image Preview"))
        self.resize(760, 560)
        self.setMinimumSize(480, 380)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # Metadata header
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.title_lbl = QLabel(_asset_filename(asset), self)
        self.title_lbl.setObjectName("sectionTitle")
        self.title_lbl.setWordWrap(False)
        self.title_lbl.setToolTip(str(getattr(asset, "url", "") or ""))

        res_text = _asset_resolution(asset)
        ext_text = _asset_ext(asset)
        size_text = _format_bytes(int(getattr(asset, "size_bytes", 0) or 0))
        domain_text = _asset_domain(asset)
        meta_parts = [p for p in (ext_text, res_text if res_text != "—" else "", size_text, domain_text) if p]
        self.meta_lbl = QLabel(" · ".join(meta_parts), self)
        self.meta_lbl.setObjectName("muted")

        hdr.addWidget(self.title_lbl, 1)
        hdr.addWidget(self.meta_lbl, 0)
        root.addLayout(hdr)

        # Detailed resolution, source tier, and EXIF/color metadata strip
        self.detail_bar = QFrame(self)
        self.detail_bar.setObjectName("ImageZoomMetaBar")
        detail_row = QHBoxLayout(self.detail_bar)
        detail_row.setContentsMargins(10, 6, 10, 6)
        detail_row.setSpacing(12)

        w = int(getattr(asset, "width", 0) or 0)
        h = int(getattr(asset, "height", 0) or 0)
        if w > 0 and h > 0:
            mp = (w * h) / 1_000_000.0
            res_detail = f"{w}x{h} ({mp:.1f} MP)" if mp >= 0.1 else f"{w}x{h}"
        else:
            res_detail = t("images.res_unknown", "Unknown")
        tier_num = int(getattr(asset, "source_tier", None) or getattr(asset, "tier", 2) or 2)
        engine_name = str(getattr(asset, "engine", "") or "smart_scrape")
        tier_detail = f"Tier {tier_num} · {engine_name}"
        exif_summary = _extract_exif_summary(asset) or t("images.exif_none", "No EXIF / Unknown")

        self.res_info_lbl = QLabel(
            t("images.zoom_res", "Resolution: {value}", value=res_detail), self.detail_bar
        )
        self.res_info_lbl.setObjectName("muted")
        self.tier_info_lbl = QLabel(
            t("images.zoom_tier", "Source: {value}", value=tier_detail), self.detail_bar
        )
        self.tier_info_lbl.setObjectName("muted")
        self.exif_info_lbl = QLabel(
            t("images.zoom_exif", "Metadata: {value}", value=exif_summary), self.detail_bar
        )
        self.exif_info_lbl.setObjectName("muted")
        self.exif_info_lbl.setWordWrap(False)

        detail_row.addWidget(self.res_info_lbl, 0)
        detail_row.addWidget(self.tier_info_lbl, 0)
        detail_row.addWidget(self.exif_info_lbl, 1)
        root.addWidget(self.detail_bar)

        # Canvas
        self.canvas_frame = QFrame(self)
        self.canvas_frame.setObjectName("ImageZoomCanvas")
        canvas_layout = QVBoxLayout(self.canvas_frame)
        canvas_layout.setContentsMargins(12, 12, 12, 12)
        self.image_lbl = QLabel(self.canvas_frame)
        self.image_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.image_lbl.setMinimumSize(320, 240)
        canvas_layout.addWidget(self.image_lbl, 1)
        root.addWidget(self.canvas_frame, 1)

        # URL + Footer actions
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.url_lbl = QLabel(str(getattr(asset, "url", "") or ""), self)
        self.url_lbl.setObjectName("muted")
        self.url_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.url_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.url_lbl.setToolTip(str(getattr(asset, "url", "") or ""))

        self.open_url_btn = QPushButton(t("images.open_source_url", "Open URL"), self)
        self.open_url_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_url_btn.clicked.connect(self._open_url)

        self.close_btn = QPushButton(t("dialogs.close", "Close"), self)
        self.close_btn.setObjectName("primary")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.accept)

        footer.addWidget(self.url_lbl, 1)
        footer.addWidget(self.open_url_btn, 0)
        footer.addWidget(self.close_btn, 0)
        root.addLayout(footer)

        self._apply_theme()
        self._render_canvas()

        # Fetch full-resolution image if full URL differs from thumbnail or nothing loaded yet
        full_url = str(getattr(asset, "original_url", "") or getattr(asset, "url", "") or "")
        if full_url and (self._pixmap is None or full_url != str(getattr(asset, "thumbnail_url", "") or "")):
            runnable = _ThumbnailFetchRunnable(
                _asset_key(asset),
                full_url,
                getattr(asset, "headers", None),
                options,
                self._dialog_cancel_event,
                parent=self,
            )
            runnable.signals.ready.connect(self._on_full_image_ready)
            self._pool.start(runnable)

    def done(self, result: int) -> None:
        self._dialog_cancel_event.set()
        super().done(result)

    def closeEvent(self, event) -> None:
        self._dialog_cancel_event.set()
        super().closeEvent(event)

    def _active_tokens(self, theme=None):
        app = QApplication.instance()
        raw = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def _apply_theme(self, theme=None) -> None:
        resolved, tokens = self._active_tokens(theme)
        if hasattr(self, "detail_bar"):
            self.detail_bar.setStyleSheet(
                f"QFrame#ImageZoomMetaBar {{ background: {tokens['surface_2']}; "
                f"border: 1px solid {tokens['border']}; border-radius: 8px; }}"
            )
        self.canvas_frame.setStyleSheet(
            f"QFrame#ImageZoomCanvas {{ background: {tokens['media_background']}; "
            f"border: 1px solid {tokens['border']}; border-radius: 10px; }}"
        )
        self.open_url_btn.setIcon(themed_icon("external_link", theme=resolved, color=tokens["text"], size=14))
        sync_widget_tree_palettes(self, resolved)

    def refresh_theme(self, theme=None) -> None:
        self._apply_theme(theme)
        self._render_canvas()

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

    def _render_canvas(self) -> None:
        if not _is_qt_valid(self.image_lbl):
            return
        if self._pixmap is not None and not self._pixmap.isNull():
            avail = self.image_lbl.size()
            target_w = max(240, avail.width() - 8)
            target_h = max(180, avail.height() - 8)
            scaled = self._pixmap.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.image_lbl.setPixmap(scaled)
            self.image_lbl.setText("")
        else:
            resolved, tokens = self._active_tokens()
            self.image_lbl.setPixmap(
                themed_icon("images", theme=resolved, color=tokens["muted"], size=48).pixmap(QSize(48, 48))
            )

    def _on_full_image_ready(self, _aid: str, _url: str, raw_bytes: bytes) -> None:
        if not _is_qt_valid(self):
            return
        pm = _pixmap_from_bytes(raw_bytes)
        if not pm.isNull():
            self._pixmap = pm
            if hasattr(self, "res_info_lbl") and (
                int(getattr(self.asset, "width", 0) or 0) <= 0 or int(getattr(self.asset, "height", 0) or 0) <= 0
            ):
                pw, ph = pm.width(), pm.height()
                if pw > 0 and ph > 0:
                    mp = (pw * ph) / 1_000_000.0
                    res_detail = f"{pw}x{ph} ({mp:.1f} MP)" if mp >= 0.1 else f"{pw}x{ph}"
                    self.res_info_lbl.setText(t("images.zoom_res", "Resolution: {value}", value=res_detail))
            if hasattr(self, "exif_info_lbl"):
                summary = _extract_exif_summary(self.asset, raw_bytes)
                if summary:
                    self.exif_info_lbl.setText(t("images.zoom_exif", "Metadata: {value}", value=summary))
            self._render_canvas()

    def _open_url(self) -> None:
        url = str(getattr(self.asset, "url", "") or "")
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._render_canvas()
        avail = max(120, self.url_lbl.width() or 260)
        fm = QFontMetrics(self.url_lbl.font())
        self.url_lbl.setText(
            fm.elidedText(str(getattr(self.asset, "url", "") or ""), Qt.TextElideMode.ElideMiddle, avail)
        )


class _ImageAssetCard(QFrame):
    """Responsive thumbnail card with top-left checkmark, top-right zoom, resolution, and format pills."""

    selection_toggled = Signal(str, bool)
    zoom_requested = Signal(str)

    def __init__(self, asset: object, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ImageAssetCard")
        self.asset = asset
        self.asset_key = _asset_key(asset)
        self._selected = bool(getattr(asset, "selected", True))
        self._pixmap: QPixmap | None = None
        self._full_name = _asset_filename(asset)

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(112)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(156)

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(5)

        # Thumbnail container with overlay corners
        self.thumb_frame = QFrame(self)
        self.thumb_frame.setObjectName("ImageAssetThumb")
        self.thumb_frame.setFixedHeight(92)
        self.thumb_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        thumb_grid = QGridLayout(self.thumb_frame)
        thumb_grid.setContentsMargins(3, 3, 3, 3)
        thumb_grid.setSpacing(2)

        self.thumb_label = QLabel(self.thumb_frame)
        self.thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.thumb_label.setStyleSheet("background: transparent; border: none;")
        thumb_grid.addWidget(self.thumb_label, 0, 0, 3, 3)

        self.check_btn = QToolButton(self.thumb_frame)
        self.check_btn.setObjectName("ImageCardCheckBtn")
        self.check_btn.setCheckable(True)
        self.check_btn.setChecked(self._selected)
        self.check_btn.setFixedSize(22, 22)
        self.check_btn.setIconSize(QSize(13, 13))
        self.check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.check_btn.setToolTip(t("images.toggle_select", "Select or deselect image"))
        self.check_btn.toggled.connect(self._on_check_toggled)

        self.zoom_btn = QToolButton(self.thumb_frame)
        self.zoom_btn.setObjectName("ImageCardZoomBtn")
        self.zoom_btn.setFixedSize(22, 22)
        self.zoom_btn.setIconSize(QSize(13, 13))
        self.zoom_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.zoom_btn.setToolTip(t("images.zoom_tooltip", "Inspect full image preview"))
        self.zoom_btn.clicked.connect(lambda: self.zoom_requested.emit(self.asset_key))

        self.res_badge = QLabel(_asset_resolution(asset), self.thumb_frame)
        self.res_badge.setObjectName("ImageCardResBadge")
        self.res_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.res_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.res_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self.ext_badge = QLabel(_asset_ext(asset), self.thumb_frame)
        self.ext_badge.setObjectName("ImageCardExtBadge")
        self.ext_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.ext_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ext_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        thumb_grid.addWidget(self.check_btn, 0, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        thumb_grid.addWidget(self.zoom_btn, 0, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        thumb_grid.setRowStretch(1, 1)
        thumb_grid.setColumnStretch(1, 1)
        thumb_grid.addWidget(self.res_badge, 2, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        thumb_grid.addWidget(self.ext_badge, 2, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)

        root.addWidget(self.thumb_frame)

        # Filename & size/domain footer
        self.name_lbl = QLabel(self)
        self.name_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.name_lbl.setStyleSheet("background: transparent; font-weight: 600;")
        self.name_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.name_lbl.setToolTip(f"{self._full_name}\n{getattr(asset, 'url', '')}")

        self.meta_lbl = QLabel(self)
        self.meta_lbl.setObjectName("muted")
        self.meta_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.meta_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        root.addWidget(self.name_lbl)
        root.addWidget(self.meta_lbl)

        self.setToolTip(f"{self._full_name}\n{getattr(asset, 'url', '')}")
        self._refresh_texts()
        self.refresh_theme()

    def _active_tokens(self, theme=None):
        app = QApplication.instance()
        raw = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def _on_check_toggled(self, checked: bool) -> None:
        self._selected = bool(checked)
        if hasattr(self.asset, "selected"):
            try:
                self.asset.selected = self._selected
            except Exception:
                pass
        self.refresh_theme()
        self.selection_toggled.emit(self.asset_key, self._selected)

    def set_selected(self, selected: bool, *, emit_signal: bool = False) -> None:
        val = bool(selected)
        self._selected = val
        if hasattr(self.asset, "selected"):
            try:
                self.asset.selected = val
            except Exception:
                pass
        with QSignalBlocker(self.check_btn):
            self.check_btn.setChecked(val)
        self.refresh_theme()
        if emit_signal:
            self.selection_toggled.emit(self.asset_key, val)

    def is_selected(self) -> bool:
        return self._selected

    def set_thumbnail_pixmap(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap if pixmap is not None and not pixmap.isNull() else None
        self._render_thumbnail()

    def _render_thumbnail(self, theme=None) -> None:
        if not _is_qt_valid(self.thumb_label):
            return
        resolved, tokens = self._active_tokens(theme)
        if self._pixmap is not None and not self._pixmap.isNull():
            target_w = max(80, self.thumb_frame.width() - 10)
            target_h = max(60, self.thumb_frame.height() - 10)
            scaled = self._pixmap.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self.thumb_label.setPixmap(scaled)
        else:
            self.thumb_label.setPixmap(
                themed_icon("images", theme=resolved, color=tokens["muted"], size=24).pixmap(QSize(24, 24))
            )

    def _refresh_texts(self) -> None:
        avail_w = max(90, self.width() - 18)
        fm = QFontMetrics(self.name_lbl.font())
        self.name_lbl.setText(fm.elidedText(self._full_name, Qt.TextElideMode.ElideMiddle, avail_w))

        size_txt = _format_bytes(int(getattr(self.asset, "size_bytes", 0) or 0))
        domain_txt = _asset_domain(self.asset)
        meta_parts = [p for p in (size_txt, domain_txt) if p]
        meta_full = " · ".join(meta_parts) if meta_parts else "web"
        mfm = QFontMetrics(self.meta_lbl.font())
        self.meta_lbl.setText(mfm.elidedText(meta_full, Qt.TextElideMode.ElideRight, avail_w))

        res_txt = _asset_resolution(self.asset)
        self.res_badge.setText(res_txt)
        self.res_badge.setVisible(res_txt != "—")
        self.ext_badge.setText(_asset_ext(self.asset))

    def refresh_theme(self, theme=None) -> None:
        if not _is_qt_valid(self):
            return
        resolved, tokens = self._active_tokens(theme)
        font_tokens = app_font_tokens()

        card_bg = _blend_hex(tokens["panel_bg"], tokens["accent"], 0.12) if self._selected else tokens["surface_2"]
        card_border = tokens["accent"] if self._selected else tokens["border"]
        border_w = "1.5px" if self._selected else "1px"
        self.setStyleSheet(
            f"QFrame#ImageAssetCard {{"
            f" background: {card_bg}; border: {border_w} solid {card_border}; border-radius: 10px;"
            f"}}"
            f"QFrame#ImageAssetCard:hover {{"
            f" border-color: {tokens['accent'] if self._selected else tokens['border_strong']};"
            f"}}"
        )
        self.thumb_frame.setStyleSheet(
            f"QFrame#ImageAssetThumb {{"
            f" background: {tokens['media_background']}; border: 1px solid {tokens['border']}; border-radius: 7px;"
            f"}}"
        )

        # Top-left check button
        if self._selected:
            chk_bg = tokens["accent"]
            chk_fg = tokens["accent_fg"]
            chk_border = tokens["accent"]
            self.check_btn.setIcon(themed_icon("check", theme=resolved, color=chk_fg, size=13))
        else:
            chk_bg = tokens["panel_bg"]
            chk_border = tokens["border_strong"]
            self.check_btn.setIcon(QPixmap())
        self.check_btn.setStyleSheet(
            f"QToolButton#ImageCardCheckBtn {{"
            f" background: {chk_bg}; border: 1.5px solid {chk_border}; border-radius: 6px; padding: 0px;"
            f"}}"
        )

        # Top-right zoom button
        self.zoom_btn.setIcon(themed_icon("zoom", theme=resolved, color=tokens["text"], size=13))
        self.zoom_btn.setStyleSheet(
            f"QToolButton#ImageCardZoomBtn {{"
            f" background: {tokens['panel_bg']}; border: 1px solid {tokens['border_strong']}; border-radius: 6px; padding: 0px;"
            f"}}"
            f"QToolButton#ImageCardZoomBtn:hover {{"
            f" background: {tokens['surface_hover']}; border-color: {tokens['accent']};"
            f"}}"
        )

        badge_font_pt = max(7, font_tokens["pt_sm"] - 2)
        pill_bg = tokens["panel_bg"]
        pill_fg = tokens["text"]
        if _contrast_ratio(QColor(pill_bg), QColor(pill_fg)) < 4.5:
            pill_fg = "#17191c" if tokens["is_light"] else "#f4f7fb"
        pill_qss = (
            f"background: {pill_bg}; color: {pill_fg}; "
            f"border: 1px solid {tokens['border_strong']}; border-radius: 5px; "
            f"padding: 1px 4px; font-size: {badge_font_pt}pt; font-weight: 600;"
        )
        self.res_badge.setStyleSheet(pill_qss)
        self.ext_badge.setStyleSheet(
            f"background: {tokens['accent_soft_hex']}; color: {pill_fg}; "
            f"border: 1px solid {tokens['border_strong']}; border-radius: 5px; "
            f"padding: 1px 4px; font-family: \"{font_tokens['mono_family']}\", Consolas, monospace; "
            f"font-size: {badge_font_pt}pt; font-weight: 700;"
        )

        self._render_thumbnail(resolved)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_texts()
        self._render_thumbnail()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            self.set_selected(not self._selected, emit_signal=True)
        super().mouseReleaseEvent(event)


class ImagesWorkspaceWidget(QWidget):
    """Workspace page for scanning, previewing, and batch-downloading RAW & high-res images."""

    discovered_count_changed = Signal(int)

    def __init__(self, parent: QWidget | None = None, *, plugin_host=None) -> None:
        super().__init__(parent)
        self._plugin_host = plugin_host
        self._shutting_down = False
        self._applying_theme = False
        self._cache_mode_cls, self._cache_policy = _resolve_cache_policy()
        self._private_mode_active: bool = self._is_private_mode()
        self._cache_policy_connected = False

        self._assets: list[object] = []
        self._asset_cards: dict[str, _ImageAssetCard] = {}
        self._ram_thumbnails: OrderedDict[str, QPixmap] = OrderedDict()
        self._private_asset_keys: set[str] = set()
        self._private_preview_keys: set[str] = set()
        self._private_job_keys: set[str] = set()
        self._pre_private_log_text: str | None = None
        self._pre_private_log_count: int = 0
        self._tier_badge_key: str = "idle"
        self._tier_badge_text: str = ""
        self._is_scanning: bool = False
        self._scan_error_reason: str = ""
        self._grid_columns: int = 4

        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(4)
        self._thumb_cancel_event = threading.Event()

        self._scan_worker: _ImageScanWorker | None = None
        self._active_scan_workers: set[_ImageScanWorker] = set()
        self._scan_cancel_event = threading.Event()
        self._scan_generation: int = 0
        self._scan_debounce_timer = QTimer(self)
        self._scan_debounce_timer.setSingleShot(True)
        self._scan_debounce_timer.setInterval(450)
        self._scan_debounce_timer.timeout.connect(self._on_scan_debounce_timeout)

        self._download_worker: _ImageDownloadWorker | None = None
        self._download_active: bool = False
        self._download_cancel_event = threading.Event()
        self._paused = False

        self._queue_rows: dict[str, int] = {}
        self._queue_assets: dict[str, object] = {}
        self._queue_progress_bars: dict[str, QProgressBar] = {}
        self._queue_outputs: dict[str, Path] = {}
        self._log_count = 0

        self._init_ui()
        self.refresh_theme()
        self.retranslate_ui()
        self._sync_assets_empty_state()
        self._update_selection_summary()
        self._update_queue_empty_state()

        if self._cache_policy is not None and hasattr(self._cache_policy, "mode_changed"):
            try:
                self._cache_policy.mode_changed.connect(self._on_cache_mode_changed)
                self._cache_policy_connected = True
            except Exception as exc:
                logger.debug("Could not connect ImagesWorkspaceWidget cache mode signal: %s", exc)

    def _is_private_mode(self) -> bool:
        policy = getattr(self, "_cache_policy", None)
        if policy is None:
            return False
        try:
            return bool(policy.is_private())
        except Exception:
            return False

    def _active_theme_and_tokens(self, theme=None):
        app = QApplication.instance()
        raw = theme if isinstance(theme, dict) else (app.property("ggu_theme") if app is not None else None)
        resolved = normalize_theme(raw) if isinstance(raw, dict) else None
        return resolved, theme_palette_tokens(resolved)

    def _sync_private_mode_cards(self) -> None:
        val = "true" if self._is_private_mode() else "false"
        for card in (
            getattr(self, "url_card", None),
            getattr(self, "assets_card", None),
            getattr(self, "bottom_dock", None),
        ):
            if card is not None and _is_qt_valid(card) and card.property("privateMode") != val:
                card.setProperty("privateMode", val)
                card.style().unpolish(card)
                card.style().polish(card)

    def _on_cache_mode_changed(self, mode) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        is_private = (
            mode == self._cache_mode_cls.PRIVATE
            if self._cache_mode_cls is not None and isinstance(mode, self._cache_mode_cls)
            else str(mode).strip().lower().endswith("private")
        )
        if is_private and not self._private_mode_active:
            self._private_mode_active = True
            self._pre_private_log_text = self.log_box.toPlainText()
            self._pre_private_log_count = self._log_count
            self._private_asset_keys.clear()
            self._private_preview_keys.clear()
            self._private_job_keys.clear()
        elif not is_private and self._private_mode_active:
            self.clear_private_session_state()
        self._sync_private_mode_cards()

    def clear_private_session_state(self) -> None:
        """Clear RAM-only Private-session previews, scanned cards, and logs without touching outputs."""
        self._private_mode_active = False

        for pkey in list(self._private_preview_keys):
            self._ram_thumbnails.pop(pkey, None)
        self._private_preview_keys.clear()
        QPixmapCache.clear()

        if self._private_asset_keys:
            remove_keys = set(self._private_asset_keys)
            self._private_asset_keys.clear()
            self._assets = [a for a in self._assets if _asset_key(a) not in remove_keys]
            for key in remove_keys:
                card = self._asset_cards.pop(key, None)
                if card is not None:
                    self.assets_grid_layout.removeWidget(card)
                    card.deleteLater()
            self._reflow_asset_grid()
            self._sync_assets_empty_state()
            self._update_selection_summary()
            self.discovered_count_changed.emit(len(self._assets))

        if self._private_job_keys:
            worker_active = bool(self._download_worker is not None and self._download_worker.isRunning())
            removable = set(self._private_job_keys)
            for row_idx in range(self.queue_table.rowCount() - 1, -1, -1):
                matched_key = next(
                    (k for k, r in self._queue_rows.items() if r == row_idx and k in removable),
                    None,
                )
                if matched_key is None:
                    continue
                status_item = self.queue_table.item(row_idx, 4)
                role = str(status_item.data(Qt.ItemDataRole.UserRole) or "").strip().lower() if status_item else ""
                if worker_active and role in ("downloading", "queued", "paused", "processing", "postprocessing"):
                    continue
                self.queue_table.removeRow(row_idx)
                self._queue_rows.pop(matched_key, None)
                self._queue_assets.pop(matched_key, None)
                self._queue_progress_bars.pop(matched_key, None)
                self._queue_outputs.pop(matched_key, None)
                self._private_job_keys.discard(matched_key)
            self._reindex_queue_rows()
            self._update_queue_empty_state()
            self._update_bottom_tab_counts()

        if self._pre_private_log_text is not None:
            if hasattr(self, "queue_log_panel"):
                self.queue_log_panel.set_log_text(self._pre_private_log_text)
                self._log_count = self.queue_log_panel.log_count()
            else:
                self.log_box.setPlainText(self._pre_private_log_text)
                self._log_count = self._pre_private_log_count
            self._pre_private_log_text = None
            self._pre_private_log_count = 0
            self._update_bottom_tab_counts()

        api = _load_image_downloader_api()
        clear_fn = api.get("clear_private_session_state")
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception as exc:
                logger.debug("Backend clear_private_session_state failed: %s", exc)

    # --- UI Construction ---

    def _init_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(12)

        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(12)
        self.url_card = self._build_url_card()
        self.assets_card = self._build_assets_card()
        self.bottom_dock = self._build_bottom_dock()
        left_col.addWidget(self.url_card, 0)
        left_col.addWidget(self.assets_card, 1)
        left_col.addWidget(self.bottom_dock, 1)

        self.options_card = self._build_options_card()
        self.options_card.setFixedWidth(388)
        outer.addLayout(left_col, 1)
        outer.addWidget(self.options_card, 0)

    def _build_url_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("UrlInputCard")
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(16, 14, 16, 14)
        vbox.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)

        self.url_title_lbl = QLabel(card)
        self.url_title_lbl.setObjectName("sectionTitle")

        self.paste_urls_btn = QPushButton(card)
        self.paste_urls_btn.setObjectName("ConverterCompactBtn")
        self.paste_urls_btn.setAutoDefault(False)
        self.paste_urls_btn.setDefault(False)
        self.paste_urls_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.paste_urls_btn.clicked.connect(self.paste_urls_from_clipboard)

        self.clear_urls_btn = QPushButton(card)
        self.clear_urls_btn.setObjectName("ConverterCompactBtn")
        self.clear_urls_btn.setAutoDefault(False)
        self.clear_urls_btn.setDefault(False)
        self.clear_urls_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_urls_btn.clicked.connect(self.clear_urls_and_assets)

        hdr.addWidget(self.url_title_lbl, 1)
        hdr.addWidget(self.paste_urls_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addWidget(self.clear_urls_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        vbox.addLayout(hdr)

        class _UrlPlainTextEdit(QPlainTextEdit):
            def keyPressEvent(self, event) -> None:
                if event is not None and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    super().keyPressEvent(event)
                    event.accept()
                    return
                super().keyPressEvent(event)

        self.url_input = _UrlPlainTextEdit(card)
        self.url_input.setObjectName("UrlInput")
        self.url_input.setMinimumHeight(76)
        self.url_input.setMaximumHeight(92)
        self.url_input.setTabChangesFocus(True)
        self.url_input.installEventFilter(self)
        self.url_input.textChanged.connect(self._on_url_text_changed)
        vbox.addWidget(self.url_input)
        return card

    def eventFilter(self, watched, event):
        if (
            watched is getattr(self, "url_input", None)
            and event is not None
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            event.accept()
            return False
        return super().eventFilter(watched, event)

    def _build_assets_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("PreviewCard")
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(14, 12, 14, 12)
        vbox.setSpacing(8)

        hdr = QHBoxLayout()
        hdr.setSpacing(6)

        self.assets_title_lbl = QLabel(card)
        self.assets_title_lbl.setObjectName("sectionTitle")

        self.tier_pill_lbl = QLabel(card)
        self.tier_pill_lbl.setObjectName("ImageTierPill")
        self.tier_pill_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.tier_pill_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self.selection_summary_lbl = QLabel(card)
        self.selection_summary_lbl.setObjectName("muted")
        self.selection_summary_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.selection_summary_lbl.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)

        self.select_all_btn = QPushButton(card)
        self.select_all_btn.setObjectName("ConverterCompactBtn")
        self.select_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_all_btn.clicked.connect(self.select_all_assets)

        self.select_none_btn = QPushButton(card)
        self.select_none_btn.setObjectName("ConverterCompactBtn")
        self.select_none_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_none_btn.clicked.connect(self.deselect_all_assets)

        hdr.addWidget(self.assets_title_lbl, 0)
        hdr.addWidget(self.tier_pill_lbl, 0)
        hdr.addStretch(1)
        hdr.addWidget(self.selection_summary_lbl, 0)
        hdr.addWidget(self.select_all_btn, 0)
        hdr.addWidget(self.select_none_btn, 0)
        vbox.addLayout(hdr)

        # Stacked grid + clean empty state
        self.assets_stack = QStackedWidget(card)
        self.assets_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.assets_empty_widget = QWidget(self.assets_stack)
        empty_lay = QVBoxLayout(self.assets_empty_widget)
        empty_lay.setContentsMargins(16, 16, 16, 16)
        empty_lay.setSpacing(6)
        empty_lay.addStretch(1)
        self.assets_empty_icon = QLabel(self.assets_empty_widget)
        self.assets_empty_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.assets_empty_title = QLabel(self.assets_empty_widget)
        self.assets_empty_title.setObjectName("sectionTitle")
        self.assets_empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.assets_empty_hint = QLabel(self.assets_empty_widget)
        self.assets_empty_hint.setObjectName("muted")
        self.assets_empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.assets_empty_hint.setWordWrap(True)
        empty_lay.addWidget(self.assets_empty_icon, 0, Qt.AlignmentFlag.AlignCenter)
        empty_lay.addWidget(self.assets_empty_title)
        empty_lay.addWidget(self.assets_empty_hint)
        empty_lay.addStretch(1)

        self.assets_scroll = QScrollArea(self.assets_stack)
        self.assets_scroll.setWidgetResizable(True)
        self.assets_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.assets_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.assets_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self.assets_grid_host = QWidget()
        self.assets_grid_host.setObjectName("ImageAssetsGridHost")
        self.assets_grid_host.setStyleSheet("QWidget#ImageAssetsGridHost { background: transparent; }")
        self.assets_grid_layout = QGridLayout(self.assets_grid_host)
        self.assets_grid_layout.setContentsMargins(0, 0, 2, 0)
        self.assets_grid_layout.setSpacing(6)
        self.assets_grid_layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.assets_scroll.setWidget(self.assets_grid_host)

        self.assets_stack.addWidget(self.assets_empty_widget)
        self.assets_stack.addWidget(self.assets_scroll)
        vbox.addWidget(self.assets_stack, 1)
        return card

    def _build_options_card(self) -> QFrame:
        card = QFrame(self)
        card.setObjectName("OptionsCard")
        card.setFixedWidth(388)
        card.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(16, 14, 16, 14)
        vbox.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        self.options_title_lbl = QLabel(card)
        self.options_title_lbl.setObjectName("sectionTitle")
        self.options_summary_lbl = QLabel(card)
        self.options_summary_lbl.setObjectName("muted")
        self.options_summary_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        hdr.addWidget(self.options_title_lbl)
        hdr.addStretch(1)
        hdr.addWidget(self.options_summary_lbl)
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

        def _make_combo() -> QComboBox:
            cb = QComboBox(card)
            cb.setMinimumWidth(0)
            cb.setFixedHeight(34)
            cb.setStyleSheet("QComboBox { min-height: 20px; max-height: 22px; padding: 5px 24px 5px 10px; }")
            cb.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
            cb.setMinimumContentsLength(10)
            if cb.view() is not None:
                cb.view().setMinimumWidth(176)
            return cb

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 11)
        grid.setColumnStretch(1, 9)

        # Row 0: Full-width Extraction Engine
        self.engine_lbl = QLabel(card)
        self.engine_lbl.setObjectName("muted")
        self.engine_combo = _make_combo()
        for key, _loc, fallback in _ENGINE_CHOICES:
            self.engine_combo.addItem(fallback, key)
        grid.addLayout(_field_block(self.engine_lbl, self.engine_combo), 0, 0, 1, 2)

        # Row 1: Save As | Min Resolution Filter
        self.save_as_lbl = QLabel(card)
        self.save_as_lbl.setObjectName("muted")
        self.save_as_combo = _make_combo()
        for key, _loc, fallback in _SAVE_AS_CHOICES:
            self.save_as_combo.addItem(fallback, key)
        self.save_as_combo.currentIndexChanged.connect(self._update_options_summary)
        grid.addLayout(_field_block(self.save_as_lbl, self.save_as_combo), 1, 0)

        self.min_res_lbl = QLabel(card)
        self.min_res_lbl.setObjectName("muted")
        self.min_res_combo = _make_combo()
        for key, _loc, fallback in _MIN_RES_CHOICES:
            self.min_res_combo.addItem(fallback, key)
        self.min_res_combo.currentIndexChanged.connect(self._on_min_res_filter_changed)
        grid.addLayout(_field_block(self.min_res_lbl, self.min_res_combo), 1, 1)

        # Row 2: Folder Structure | Parallel Streams
        self.folder_struct_lbl = QLabel(card)
        self.folder_struct_lbl.setObjectName("muted")
        self.folder_struct_combo = _make_combo()
        for key, _loc, fallback in _FOLDER_STRUCTURES:
            self.folder_struct_combo.addItem(fallback, key)
        grid.addLayout(_field_block(self.folder_struct_lbl, self.folder_struct_combo), 2, 0)

        self.streams_lbl = QLabel(card)
        self.streams_lbl.setObjectName("muted")
        self.streams_combo = _make_combo()
        for val in _STREAM_COUNTS:
            self.streams_combo.addItem(str(val), val)
        idx_4 = self.streams_combo.findData(4)
        if idx_4 >= 0:
            self.streams_combo.setCurrentIndex(idx_4)
        grid.addLayout(_field_block(self.streams_lbl, self.streams_combo), 2, 1)

        # Row 3: Save To full-width QLineEdit on own row + Browse... / Open Folder 50/50 underneath
        self.save_to_lbl = QLabel(card)
        self.save_to_lbl.setObjectName("muted")
        save_col = QVBoxLayout()
        save_col.setContentsMargins(0, 0, 0, 0)
        save_col.setSpacing(6)
        self.output_dir_edit = QLineEdit(card)
        self.output_dir_edit.setFixedHeight(34)
        default_img_dir = str(Path(get_default_output_dir()) / "Images")
        self.output_dir_edit.setText(default_img_dir)
        save_col.addWidget(self.output_dir_edit)

        save_btn_row = QHBoxLayout()
        save_btn_row.setContentsMargins(0, 0, 0, 0)
        save_btn_row.setSpacing(8)
        self.browse_dir_btn = QPushButton(card)
        self.browse_dir_btn.setFixedHeight(34)
        self.browse_dir_btn.setAutoDefault(False)
        self.browse_dir_btn.setDefault(False)
        self.browse_dir_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 22px; padding: 5px 12px; }")
        self.browse_dir_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.browse_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.browse_dir_btn.clicked.connect(self._browse_output_dir)

        self.open_folder_btn = QPushButton(card)
        self.open_folder_btn.setFixedHeight(34)
        self.open_folder_btn.setAutoDefault(False)
        self.open_folder_btn.setDefault(False)
        self.open_folder_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 22px; padding: 5px 12px; }")
        self.open_folder_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.open_folder_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_folder_btn.clicked.connect(self._open_output_folder)

        save_btn_row.addWidget(self.browse_dir_btn, 1)
        save_btn_row.addWidget(self.open_folder_btn, 1)
        save_col.addLayout(save_btn_row)
        grid.addLayout(_field_block(self.save_to_lbl, save_col), 3, 0, 1, 2)

        # Row 4-5: Toggles
        def _toggle_row(title_lbl: QLabel, toggle: AnimatedToggleSwitch) -> QHBoxLayout:
            row = QHBoxLayout()
            row.setContentsMargins(0, 2, 0, 0)
            row.setSpacing(10)
            row.addWidget(title_lbl, 1)
            row.addWidget(toggle, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return row

        self.strip_exif_lbl = QLabel(card)
        self.strip_exif_toggle = AnimatedToggleSwitch("", card)
        self.strip_exif_toggle.setChecked(False)
        self.strip_exif_toggle.toggled.connect(self._update_options_summary)
        grid.addLayout(_toggle_row(self.strip_exif_lbl, self.strip_exif_toggle), 4, 0, 1, 2)

        self.dedupe_lbl = QLabel(card)
        self.dedupe_toggle = AnimatedToggleSwitch("", card)
        self.dedupe_toggle.setChecked(True)
        grid.addLayout(_toggle_row(self.dedupe_lbl, self.dedupe_toggle), 5, 0, 1, 2)

        vbox.addLayout(grid)
        vbox.addStretch(1)

        # Action Footer: [Primary Download] / [Pause | Cancel]
        footer_vbox = QVBoxLayout()
        footer_vbox.setContentsMargins(0, 4, 0, 0)
        footer_vbox.setSpacing(8)

        self.download_btn = QPushButton(card)
        self.download_btn.setObjectName("primary")
        self.download_btn.setFixedHeight(36)
        self.download_btn.setAutoDefault(False)
        self.download_btn.setDefault(False)
        self.download_btn.setStyleSheet("QPushButton#primary { min-height: 22px; max-height: 22px; padding: 6px 14px; }")
        self.download_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.download_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_btn.clicked.connect(self.start_downloads)
        footer_vbox.addWidget(self.download_btn)

        sec_row = QHBoxLayout()
        sec_row.setContentsMargins(0, 0, 0, 0)
        sec_row.setSpacing(8)

        self.pause_btn = QPushButton(card)
        self.pause_btn.setFixedHeight(34)
        self.pause_btn.setAutoDefault(False)
        self.pause_btn.setDefault(False)
        self.pause_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 22px; padding: 5px 12px; }")
        self.pause_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_btn.clicked.connect(self._toggle_pause_resume)

        self.cancel_btn = QPushButton(card)
        self.cancel_btn.setFixedHeight(34)
        self.cancel_btn.setAutoDefault(False)
        self.cancel_btn.setDefault(False)
        self.cancel_btn.setStyleSheet("QPushButton { min-height: 20px; max-height: 22px; padding: 5px 12px; }")
        self.cancel_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self._cancel_downloads)

        sec_row.addWidget(self.pause_btn, 1)
        sec_row.addWidget(self.cancel_btn, 1)
        footer_vbox.addLayout(sec_row)
        vbox.addLayout(footer_vbox)
        return card

    def _build_bottom_dock(self) -> QFrame:
        dock = QFrame(self)
        dock.setObjectName("LowerDock")
        dock.setMinimumHeight(168)
        dock.setMaximumHeight(240)
        vbox = QVBoxLayout(dock)
        vbox.setContentsMargins(14, 10, 14, 10)
        vbox.setSpacing(6)

        # Queue page with stacked empty overlay
        queue_page = QWidget(dock)
        qp_stack = QStackedLayout(queue_page)
        qp_stack.setStackingMode(QStackedLayout.StackingMode.StackAll)
        qp_stack.setContentsMargins(0, 0, 0, 0)

        self.queue_table = QTableWidget(0, 7, queue_page)
        self.queue_table.setObjectName("ImagesQueueTable")
        self.queue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.queue_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.queue_table.setAlternatingRowColors(False)
        self.queue_table.verticalHeader().setVisible(False)
        self.queue_table.setMinimumHeight(105)

        header = self.queue_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(0, 34)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(5, 110)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.Fixed)
        self.queue_table.setColumnWidth(6, 92)
        header.sectionResized.connect(self._on_queue_section_resized)
        self.queue_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self._show_queue_context_menu)
        self.queue_table.itemSelectionChanged.connect(self.refresh_viewer_integration)

        self.queue_empty_overlay = QWidget(queue_page)
        self.queue_empty_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.queue_empty_overlay.setStyleSheet("background: transparent;")
        eo_lay = QVBoxLayout(self.queue_empty_overlay)
        eo_lay.setContentsMargins(16, 26, 16, 12)
        eo_lay.setSpacing(4)
        eo_lay.addStretch(1)
        self.queue_empty_title_lbl = QLabel(self.queue_empty_overlay)
        self.queue_empty_title_lbl.setObjectName("sectionTitle")
        self.queue_empty_title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_empty_hint_lbl = QLabel(self.queue_empty_overlay)
        self.queue_empty_hint_lbl.setObjectName("muted")
        self.queue_empty_hint_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_empty_hint_lbl.setWordWrap(True)
        eo_lay.addWidget(self.queue_empty_title_lbl)
        eo_lay.addWidget(self.queue_empty_hint_lbl)
        eo_lay.addStretch(1)

        qp_stack.addWidget(self.queue_table)
        qp_stack.addWidget(self.queue_empty_overlay)
        self.queue_empty_overlay.raise_()

        self.queue_log_panel = QueueAndLogPanel(
            dock,
            queue_widget=queue_page,
            queue_label=t("images.tab_queue_base", "Download Queue"),
            log_label=t("images.tab_log_base", "Log Stream"),
            log_object_name="LogStream",
        )
        self.open_in_viewer_btn = QPushButton(self.queue_log_panel.queue_toolbar_page)
        self.open_in_viewer_btn.setObjectName("ImagesOpenInViewerBtn")
        self.open_in_viewer_btn.setAutoDefault(False)
        self.open_in_viewer_btn.setDefault(False)
        self.open_in_viewer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_in_viewer_btn.setEnabled(False)
        self.open_in_viewer_btn.hide()
        self.open_in_viewer_btn.clicked.connect(self._open_selected_output_in_viewer)

        self.clear_queue_btn = QPushButton(self.queue_log_panel.queue_toolbar_page)
        self.clear_queue_btn.setObjectName("ConverterCompactBtn")
        self.clear_queue_btn.setAutoDefault(False)
        self.clear_queue_btn.setDefault(False)
        self.clear_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_queue_btn.clicked.connect(self.clear_queue)
        self.queue_log_panel.add_queue_toolbar_widget(self.open_in_viewer_btn)
        self.queue_log_panel.add_queue_toolbar_widget(self.clear_queue_btn)
        self.queue_log_panel.log_cleared.connect(self._on_panel_log_cleared)

        # Compatibility aliases for existing references/tests
        self.bottom_tab_bar = self.queue_log_panel.tab_bar_frame
        self.queue_tab_btn = self.queue_log_panel.queue_tab_btn
        self.log_tab_btn = self.queue_log_panel.log_tab_btn
        self.bottom_stack = self.queue_log_panel.content_stack
        self.log_box = self.queue_log_panel.log_box
        self.log_buffer = self.queue_log_panel.log_buffer

        vbox.addWidget(self.queue_log_panel, 1)
        return dock

    # --- Actions: URL Input, Sample, Scan, Selection ---

    def paste_urls_from_clipboard(self) -> None:
        """Paste URLs from the system clipboard into the URL box without duplicating existing lines."""
        cb = QApplication.clipboard()
        clip_text = cb.text() if cb is not None else ""
        if not clip_text or not clip_text.strip():
            return
        existing = self.url_input.toPlainText().strip()
        if not existing:
            self.url_input.setPlainText(clip_text.strip())
            return
        existing_lines = [ln.strip() for ln in existing.splitlines() if ln.strip()]
        seen = set(existing_lines)
        added = [ln.strip() for ln in clip_text.splitlines() if ln.strip() and ln.strip() not in seen]
        if added:
            self.url_input.setPlainText("\n".join(existing_lines + added))

    def load_sample_urls(self) -> None:
        """Populate the URL box with representative high-res & CDN image links."""
        self.url_input.setPlainText("\n".join(_SAMPLE_IMAGE_URLS))

    def clear_urls_and_assets(self) -> None:
        """Clear input URLs and discovered asset cards."""
        self._scan_debounce_timer.stop()
        self._scan_cancel_event.set()
        self._scan_generation += 1
        self._is_scanning = False
        self._scan_error_reason = ""
        with QSignalBlocker(self.url_input):
            self.url_input.clear()
        self._clear_discovered_assets()
        self._set_tier_badge("idle", t("images.tier_idle", "Idle"))

    def clear_workspace(self) -> None:
        """Reset URLs, scan timers, discovered assets, queue, and log stream cleanly (Ctrl+N)."""
        self.clear_urls_and_assets()
        self.clear_queue()
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.clear_log()
        else:
            self.log_box.clear()
            self._log_count = 0
            self._update_bottom_tab_counts()

    def _clear_discovered_assets(self, *, keep_scanning_state: bool = False) -> None:
        self._thumb_cancel_event.set()
        self._thumb_cancel_event = threading.Event()
        for card in list(self._asset_cards.values()):
            self.assets_grid_layout.removeWidget(card)
            card.deleteLater()
        self._asset_cards.clear()
        self._assets.clear()
        self._ram_thumbnails.clear()
        self._private_asset_keys.clear()
        self._private_preview_keys.clear()
        if not keep_scanning_state:
            self._is_scanning = False
            self._scan_error_reason = ""
            self._set_tier_badge("idle", "")
        self._sync_assets_empty_state()
        self._update_selection_summary()
        self.discovered_count_changed.emit(0)

    def _build_options_from_ui(self) -> object:
        api = _load_image_downloader_api()
        opts_cls = api["ImageDownloadOptions"]
        streams = self.streams_combo.currentData()
        try:
            parallel = max(1, int(streams))
        except (TypeError, ValueError):
            parallel = 4
        out_dir = self.output_dir_edit.text().strip() or str(Path(get_default_output_dir()) / "Images")
        return opts_cls(
            output_dir=out_dir,
            engine=str(self.engine_combo.currentData() or "auto"),
            save_as=str(self.save_as_combo.currentData() or "original"),
            min_resolution=str(self.min_res_combo.currentData() or "any"),
            folder_structure=str(self.folder_struct_combo.currentData() or "flat"),
            parallel_streams=parallel,
            strip_exif=bool(self.strip_exif_toggle.isChecked()),
            dedupe_sha256=bool(self.dedupe_toggle.isChecked()),
        )

    def _on_url_text_changed(self) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._scan_debounce_timer.stop()
        self._scan_cancel_event.set()
        self._scan_generation += 1

        urls = _parse_input_urls(self.url_input.toPlainText())
        if not urls:
            self._clear_discovered_assets()
            self._set_tier_badge("idle", t("images.tier_idle", "Idle"))
            return
        self._scan_debounce_timer.start(450)

    def _on_scan_debounce_timeout(self) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if _parse_input_urls(self.url_input.toPlainText()):
            self.scan_media()

    def scan_media(self) -> None:
        """Parse URLs and run async 3-tier extraction."""
        urls = _parse_input_urls(self.url_input.toPlainText())
        if not urls:
            self._append_log("[Images] No valid HTTP/HTTPS URLs to scan.")
            return

        self._scan_cancel_event.set()
        self._scan_cancel_event = threading.Event()
        self._scan_generation += 1
        scan_gen = self._scan_generation
        self._scan_error_reason = ""
        self._is_scanning = True
        self._clear_discovered_assets(keep_scanning_state=True)
        self._set_tier_badge("scanning", t("images.loading_title", "Loading..."))
        self._sync_assets_empty_state()

        options = self._build_options_from_ui()
        worker = _ImageScanWorker(urls, options, self._scan_cancel_event, parent=self)
        self._active_scan_workers.add(worker)
        worker.assets_ready.connect(lambda assets, tier_label, g=scan_gen: self._on_scan_ready(assets, tier_label, gen=g))
        worker.log_emitted.connect(self._append_log)
        worker.failed.connect(lambda err, g=scan_gen: self._on_scan_failed(err, gen=g))
        worker.finished.connect(lambda w=worker: self._on_scan_finished(w))
        self._scan_worker = worker
        worker.start()

    def _on_scan_ready(self, assets: list[object], tier_label: str, *, gen: int | None = None) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if gen is not None and gen != self._scan_generation:
            return
        self._is_scanning = False
        self._scan_error_reason = ""
        discovered_assets = list(assets or [])
        self.set_discovered_assets(discovered_assets, tier_label=tier_label)
        self._append_log(f"[Images] Discovered {len(discovered_assets)} asset(s) ({tier_label or 'ready'}).")

    def _on_scan_failed(self, err: str, *, gen: int | None = None) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if gen is not None and gen != self._scan_generation:
            return
        self._is_scanning = False
        reason = str(err or "").strip() or t("images.scan_error_generic", "Failed to extract images from the provided URL.")
        self._scan_error_reason = reason
        self._set_tier_badge("error", t("images.tier_failed", "Scan failed"))
        self._sync_assets_empty_state()
        self._append_log(f"[Images][ERROR] Scan failed: {reason}")

    def _on_scan_finished(self, worker: _ImageScanWorker | None = None) -> None:
        if worker is not None:
            self._active_scan_workers.discard(worker)
            if self._scan_worker is worker:
                self._scan_worker = None
            if _is_qt_valid(worker):
                worker.deleteLater()

    def set_discovered_assets(self, assets: list[object], *, tier_label: str = "") -> None:
        """Populate the 4-column Discovered Assets grid and start async thumbnail previews."""
        self._clear_discovered_assets()
        self._assets = list(assets or [])

        if tier_label:
            self._set_tier_badge("ready", tier_label)
        elif self._assets:
            self._set_tier_badge("ready", t("images.tier_ready", "Ready"))
        else:
            self._set_tier_badge("idle", "")

        options = self._build_options_from_ui()
        is_private = self._is_private_mode()
        for asset in self._assets:
            key = _asset_key(asset)
            if is_private:
                self._private_asset_keys.add(key)
            card = _ImageAssetCard(asset, self.assets_grid_host)
            card.selection_toggled.connect(self._on_card_selection_toggled)
            card.zoom_requested.connect(self._open_zoom_dialog)
            self._asset_cards[key] = card

            cached_pm = self._ram_thumbnails.get(key)
            if cached_pm is not None and not cached_pm.isNull():
                card.set_thumbnail_pixmap(cached_pm)
            else:
                thumb_url = str(getattr(asset, "thumbnail_url", "") or getattr(asset, "url", "") or "")
                if thumb_url:
                    runnable = _ThumbnailFetchRunnable(
                        key,
                        thumb_url,
                        getattr(asset, "headers", None),
                        options,
                        self._thumb_cancel_event,
                        parent=self,
                    )
                    runnable.signals.ready.connect(self._on_thumbnail_ready)
                    self._thumb_pool.start(runnable)

        avail_w = max(self.assets_scroll.viewport().width(), self.assets_card.width() - 32)
        self._update_grid_columns_for_width(avail_w)
        self._apply_resolution_filter()
        QTimer.singleShot(0, self, self._sync_grid_columns)

    def _on_thumbnail_ready(self, asset_key: str, _url: str, raw_bytes: bytes) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        pm = _pixmap_from_bytes(raw_bytes)
        if pm.isNull():
            return
        self._ram_thumbnails[asset_key] = pm
        self._ram_thumbnails.move_to_end(asset_key)
        while len(self._ram_thumbnails) > _MAX_RAM_THUMBNAILS:
            self._ram_thumbnails.popitem(last=False)
        if self._is_private_mode():
            self._private_preview_keys.add(asset_key)

        card = self._asset_cards.get(asset_key)
        if card is not None and _is_qt_valid(card):
            card.set_thumbnail_pixmap(pm)

    def _on_card_selection_toggled(self, _asset_key: str, _selected: bool) -> None:
        self._update_selection_summary()

    def _visible_assets(self) -> list[object]:
        min_px = _parse_min_res_px(self.min_res_combo.currentData()) if hasattr(self, "min_res_combo") else 0
        return [a for a in self._assets if _asset_matches_min_res(a, min_px)]

    def _on_min_res_filter_changed(self, _index: int = 0) -> None:
        self._apply_resolution_filter()

    def _apply_resolution_filter(self) -> None:
        visible = self._visible_assets()
        visible_keys = {_asset_key(a) for a in visible}
        for key, card in self._asset_cards.items():
            card.setVisible(key in visible_keys)
        self._reflow_asset_grid()
        self._sync_assets_empty_state()
        self._update_selection_summary()
        self.discovered_count_changed.emit(len(visible))

    def select_all_assets(self) -> None:
        """Select every visible discovered image card."""
        visible_keys = {_asset_key(a) for a in self._visible_assets()}
        for key, card in self._asset_cards.items():
            if key in visible_keys:
                card.set_selected(True, emit_signal=False)
        self._update_selection_summary()

    def deselect_all_assets(self) -> None:
        """Deselect every visible discovered image card."""
        visible_keys = {_asset_key(a) for a in self._visible_assets()}
        for key, card in self._asset_cards.items():
            if key in visible_keys:
                card.set_selected(False, emit_signal=False)
        self._update_selection_summary()

    def selected_assets(self) -> list[object]:
        """Return the list of currently visible & selected ImageAsset objects."""
        out: list[object] = []
        for asset in self._visible_assets():
            card = self._asset_cards.get(_asset_key(asset))
            if card.is_selected() if card is not None else bool(getattr(asset, "selected", False)):
                out.append(asset)
        return out

    def _open_zoom_dialog(self, asset_key: str) -> None:
        card = self._asset_cards.get(asset_key)
        if card is None:
            return
        pm = self._ram_thumbnails.get(asset_key) or card._pixmap
        dlg = _ImageZoomDialog(
            card.asset,
            pm,
            self._build_options_from_ui(),
            self._thumb_pool,
            self._thumb_cancel_event,
            parent=self,
        )
        dlg.exec()

    def _sync_grid_columns(self) -> None:
        if not self._shutting_down and _is_qt_valid(self) and hasattr(self, "assets_scroll") and _is_qt_valid(self.assets_scroll):
            avail_w = max(self.assets_scroll.viewport().width(), self.assets_card.width() - 32)
            self._update_grid_columns_for_width(avail_w)

    def _update_grid_columns_for_width(self, host_w: int) -> None:
        # Prefer 4 columns on desktop widths (1280x720..1920x1080) and degrade cleanly if narrow
        if host_w >= 460:
            new_cols = 4
        elif host_w >= 340:
            new_cols = 3
        else:
            new_cols = 2
        if new_cols != self._grid_columns:
            self._grid_columns = new_cols
            self._reflow_asset_grid()

    def _reflow_asset_grid(self) -> None:
        while self.assets_grid_layout.count():
            self.assets_grid_layout.takeAt(0)
        cols = max(2, min(4, self._grid_columns))
        for c in range(4):
            self.assets_grid_layout.setColumnStretch(c, 1 if c < cols else 0)
        visible = self._visible_assets()
        for idx, asset in enumerate(visible):
            card = self._asset_cards.get(_asset_key(asset))
            if card is None:
                continue
            card.setVisible(True)
            self.assets_grid_layout.addWidget(card, idx // cols, idx % cols)

    def _sync_assets_empty_state(self) -> None:
        visible = self._visible_assets()
        has_visible = bool(visible)
        self.assets_stack.setCurrentIndex(1 if has_visible else 0)
        self.select_all_btn.setEnabled(has_visible)
        self.select_none_btn.setEnabled(has_visible)
        if not has_visible and getattr(self, "_is_scanning", False):
            self.assets_empty_title.setText(t("images.loading_title", "Loading..."))
            self.assets_empty_hint.setText(
                t("images.loading_hint", "Discovering images and media assets...")
            )
        elif not has_visible and getattr(self, "_scan_error_reason", ""):
            self.assets_empty_title.setText(
                t("images.scan_error_title", "Unable to load images")
            )
            self.assets_empty_hint.setText(self._scan_error_reason)
        elif not has_visible and self._assets:
            self.assets_empty_title.setText(
                t("images.filtered_empty_title", "No images match the resolution filter")
            )
            self.assets_empty_hint.setText(
                t("images.filtered_empty_hint", "Lower Min Resolution Filter or select All to view all discovered images")
            )
        else:
            self.assets_empty_title.setText(t("images.empty_assets_title", "No images discovered yet"))
            self.assets_empty_hint.setText(
                t("images.empty_assets_hint", "Paste image, gallery, or webpage URLs above to discover assets automatically.")
            )

    def _set_tier_badge(self, state: str, text: str) -> None:
        self._tier_badge_key = state
        self._tier_badge_text = text
        label = text or t("images.tier_idle", "Idle")
        self.tier_pill_lbl.setText(label)
        self._style_tier_badge()

    def _style_tier_badge(self, theme=None) -> None:
        if not hasattr(self, "tier_pill_lbl") or not _is_qt_valid(self.tier_pill_lbl):
            return
        _, tokens = self._active_theme_and_tokens(theme)
        font_tokens = app_font_tokens()
        state = self._tier_badge_key
        if state == "ready":
            bg, fg, border = tokens["remux_bg"], tokens["remux_fg"], tokens["remux_border"]
        elif state == "scanning":
            bg, fg, border = tokens["accent_soft"], tokens["text"], tokens["accent"]
        elif state == "error":
            bg, fg, border = tokens["danger_soft"], tokens["danger"], tokens["danger_border"]
        else:
            bg, fg, border = tokens["surface_2"], tokens["muted"], tokens["border"]
        self.tier_pill_lbl.setStyleSheet(
            f"QLabel#ImageTierPill {{"
            f" background: {bg}; color: {fg}; border: 1px solid {border}; "
            f" border-radius: 10px; padding: 2px 9px; font-size: {font_tokens['pt_sm']}pt; font-weight: 600;"
            f"}}"
        )

    def _update_selection_summary(self) -> None:
        visible = self._visible_assets()
        total = len(visible)
        selected = [
            a for a in visible
            if (self._asset_cards[_asset_key(a)].is_selected() if _asset_key(a) in self._asset_cards else bool(getattr(a, "selected", False)))
        ]
        sel_count = len(selected)
        total_bytes = sum(max(0, int(getattr(a, "size_bytes", 0) or 0)) for a in selected)
        size_str = _format_bytes(total_bytes) or "0 B"
        self.selection_summary_lbl.setText(
            t(
                "images.selection_summary",
                "{selected} / {total} selected · {size}",
                selected=sel_count,
                total=total,
                size=size_str,
            )
        )

        running = bool(
            self._download_active
            or (self._download_worker is not None and _is_qt_valid(self._download_worker) and self._download_worker.isRunning())
        )
        can_download = sel_count > 0 and not running
        self.download_btn.setEnabled(can_download)
        resolved, tokens = self._active_theme_and_tokens()
        dl_icon_color = tokens["accent_fg"] if can_download else tokens["muted"]
        self.download_btn.setIcon(themed_icon("download", theme=resolved, color=dl_icon_color, size=16))
        if sel_count == 1:
            self.download_btn.setText(t("images.download_btn_single", "Download 1 Selected Image"))
        else:
            self.download_btn.setText(
                t("images.download_btn_plural", "Download {count} Selected Images", count=sel_count)
            )

    def _update_options_summary(self) -> None:
        save_label = self.save_as_combo.currentText() if hasattr(self, "save_as_combo") else "Original (Raw)"
        exif_label = (
            t("images.exif_stripped", "EXIF Stripped")
            if self.strip_exif_toggle.isChecked()
            else t("images.exif_kept", "EXIF Kept")
        )
        self.options_summary_lbl.setText(f"{save_label} · {exif_label}")

    # --- Actions: Browse, Download Queue, Log Stream ---

    def _browse_output_dir(self) -> None:
        start = self.output_dir_edit.text().strip() or str(get_default_output_dir())
        chosen = QFileDialog.getExistingDirectory(
            self,
            t("images.browse_title", "Select Image Save Folder"),
            start,
        )
        if chosen:
            self.output_dir_edit.setText(chosen)

    def _open_output_folder(self) -> None:
        target = Path(self.output_dir_edit.text().strip() or get_default_output_dir())
        target.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    def start_downloads(self) -> None:
        """Queue selected images and launch async ImageDownloader worker."""
        if self._download_worker is not None and self._download_worker.isRunning():
            return
        chosen = self.selected_assets()
        if not chosen:
            return

        options = self._build_options_from_ui()
        self._download_cancel_event = threading.Event()
        self._paused = False
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText(t("images.pause_btn", "Pause"))
        self.cancel_btn.setEnabled(True)
        self.download_btn.setEnabled(False)

        is_private = self._is_private_mode()
        for asset in chosen:
            key = _asset_key(asset)
            if is_private:
                self._private_job_keys.add(key)
            self._upsert_queue_row(asset)

        self._update_queue_empty_state()
        self._update_bottom_tab_counts()
        self.refresh_viewer_integration()

        worker = _ImageDownloadWorker(chosen, options, self._download_cancel_event, parent=self)
        worker.item_progress.connect(self._on_download_progress)
        worker.item_status.connect(self._on_download_status)
        worker.item_done.connect(self._on_download_item_done)
        worker.log_emitted.connect(self._append_log)
        worker.batch_finished.connect(self._on_download_batch_finished)
        worker.failed.connect(self._on_download_failed)
        worker.finished.connect(lambda w=worker: self._on_download_worker_finished(w))
        self._download_worker = worker
        self._download_active = True
        worker.start()

    def _upsert_queue_row(self, asset: object) -> int:
        key = _asset_key(asset)
        if key in self._queue_rows:
            row_idx = self._queue_rows[key]
        else:
            row_idx = self.queue_table.rowCount()
            self.queue_table.insertRow(row_idx)
            self.queue_table.setRowHeight(row_idx, 34)
            self._queue_rows[key] = row_idx
        self._queue_assets[key] = asset

        idx_item = QTableWidgetItem(str(row_idx + 1))
        idx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        idx_item.setData(Qt.ItemDataRole.UserRole, key)
        self.queue_table.setItem(row_idx, 0, idx_item)

        full_name = _asset_filename(asset)
        url = str(getattr(asset, "url", "") or "")
        col_w = max(90, self.queue_table.columnWidth(1) - 12)
        fm = QFontMetrics(self.queue_table.font())
        elided_name = fm.elidedText(full_name, Qt.TextElideMode.ElideMiddle, col_w)
        file_item = QTableWidgetItem(elided_name)
        file_item.setData(Qt.ItemDataRole.ToolTipRole, f"{full_name}\n{url}" if url else full_name)
        file_item.setData(Qt.ItemDataRole.UserRole, full_name)
        self.queue_table.setItem(row_idx, 1, file_item)

        res_item = QTableWidgetItem(_asset_resolution(asset))
        res_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_table.setItem(row_idx, 2, res_item)

        eng_item = QTableWidgetItem(str(getattr(asset, "engine", "") or "auto"))
        eng_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_table.setItem(row_idx, 3, eng_item)

        status_item = QTableWidgetItem(self._localized_status("queued"))
        status_item.setData(Qt.ItemDataRole.UserRole, "queued")
        self.queue_table.setItem(row_idx, 4, status_item)

        pbar = QProgressBar(self.queue_table)
        pbar.setRange(0, 100)
        pbar.setValue(0)
        pbar.setTextVisible(True)
        self.queue_table.setCellWidget(row_idx, 5, pbar)
        self._queue_progress_bars[key] = pbar

        resolved, tokens = self._active_theme_and_tokens()
        reveal_btn = QPushButton(t("images.reveal", "Reveal"), self.queue_table)
        reveal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reveal_btn.setEnabled(False)
        reveal_btn.setIcon(themed_icon("external_link", theme=resolved, color=tokens["text"], size=13))
        reveal_btn.setStyleSheet("QPushButton { padding: 2px 8px; min-height: 20px; }")
        reveal_btn.clicked.connect(lambda _c=False, k=key: self._reveal_queue_output(k))
        self.queue_table.setCellWidget(row_idx, 6, reveal_btn)
        return row_idx

    def _reveal_queue_output(self, asset_key: str) -> None:
        out_path = self._queue_outputs.get(asset_key)
        if out_path is not None:
            _reveal_path_in_explorer(out_path)

    def set_plugin_host(self, plugin_host) -> None:
        """Attach (or detach) the active ``PluginHost`` for optional GGU Viewer integration."""
        self._plugin_host = plugin_host
        self.refresh_viewer_integration()

    def _resolve_plugin_host(self):
        if self._plugin_host is not None:
            return self._plugin_host
        win = self.window()
        return getattr(win, "plugin_host", None) if win is not None else None

    def _find_file_viewer_command(self):
        host = self._resolve_plugin_host()
        if host is None:
            return None
        try:
            for entry in host.list_active_commands():
                if entry.id == "file_viewer.open_path" and host.is_active(entry.plugin_id):
                    return entry
        except Exception:
            return None
        return None

    def _key_for_queue_row(self, row_idx: int) -> str:
        if not hasattr(self, "queue_table") or row_idx < 0 or row_idx >= self.queue_table.rowCount():
            return ""
        idx_item = self.queue_table.item(row_idx, 0)
        if idx_item is not None:
            stored = str(idx_item.data(Qt.ItemDataRole.UserRole) or "")
            if stored:
                return stored
        for key, mapped_row in self._queue_rows.items():
            if mapped_row == row_idx:
                return key
        return ""

    def _selected_or_latest_completed_output(self) -> Path | None:
        if hasattr(self, "queue_table") and _is_qt_valid(self.queue_table):
            cur_row = self.queue_table.currentRow()
            if cur_row >= 0:
                key = self._key_for_queue_row(cur_row)
                out_path = self._queue_outputs.get(key)
                if out_path is not None and out_path.exists():
                    return out_path
            for row_idx in range(self.queue_table.rowCount() - 1, -1, -1):
                key = self._key_for_queue_row(row_idx)
                out_path = self._queue_outputs.get(key)
                if out_path is not None and out_path.exists():
                    return out_path
        return None

    def refresh_viewer_integration(self) -> None:
        """Show/enable optional Open in GGU Viewer toolbar button when registered."""
        btn = getattr(self, "open_in_viewer_btn", None)
        if btn is None or not _is_qt_valid(btn):
            return
        if self._find_file_viewer_command() is None:
            btn.hide()
            btn.setEnabled(False)
            return
        btn.show()
        btn.setEnabled(self._selected_or_latest_completed_output() is not None)

    def _open_path_in_viewer(self, path: Path | str | None) -> bool:
        if path is None:
            return False
        target = Path(path)
        if not target.exists():
            return False
        cmd = self._find_file_viewer_command()
        if cmd is None or not callable(cmd.callback):
            return False
        try:
            return bool(cmd.callback(str(target)))
        except Exception as exc:
            logger.debug("file_viewer.open_path invocation failed: %s", exc)
            return False

    def _open_selected_output_in_viewer(self) -> bool:
        return self._open_path_in_viewer(self._selected_or_latest_completed_output())

    def _build_queue_context_menu(self, row_idx: int):
        from PySide6.QtWidgets import QMenu

        menu = QMenu(self)
        key = self._key_for_queue_row(row_idx)
        out_path = self._queue_outputs.get(key)
        ready = bool(out_path is not None and out_path.exists())

        act_reveal = menu.addAction(t("images.reveal", "Reveal"))
        act_reveal.setEnabled(ready)
        if key:
            act_reveal.triggered.connect(lambda _c=False, k=key: self._reveal_queue_output(k))

        actions: dict[str, object] = {"reveal": act_reveal}
        if self._find_file_viewer_command() is not None:
            act_viewer = menu.addAction(t("images.open_in_viewer", "Open in GGU Viewer"))
            act_viewer.setEnabled(ready)
            if out_path is not None:
                act_viewer.triggered.connect(
                    lambda _c=False, p=out_path: self._open_path_in_viewer(p)
                )
            actions["open_in_viewer"] = act_viewer

        menu._queue_actions = actions  # type: ignore[attr-defined]
        resolved, _ = self._active_theme_and_tokens()
        sync_widget_tree_palettes(menu, resolved)
        return menu

    def _show_queue_context_menu(self, pos) -> None:
        if not hasattr(self, "queue_table") or not _is_qt_valid(self.queue_table):
            return
        idx = self.queue_table.indexAt(pos)
        row_idx = idx.row() if idx.isValid() else self.queue_table.currentRow()
        if row_idx < 0 or row_idx >= self.queue_table.rowCount():
            return
        menu = self._build_queue_context_menu(row_idx)
        menu.exec(self.queue_table.viewport().mapToGlobal(pos))

    def _localized_status(self, status: str) -> str:
        norm = str(status or "queued").strip().lower()
        mapping = {
            "queued": ("images.status_queued", "Queued"),
            "downloading": ("images.status_downloading", "Downloading"),
            "processing": ("images.status_processing", "Processing"),
            "postprocessing": ("images.status_processing", "Processing"),
            "paused": ("images.status_paused", "Paused"),
            "completed": ("images.status_completed", "Completed"),
            "done": ("images.status_completed", "Completed"),
            "skipped": ("images.status_skipped", "Skipped"),
            "failed": ("images.status_failed", "Failed"),
            "cancelled": ("images.status_cancelled", "Cancelled"),
        }
        key, fallback = mapping.get(norm, ("images.status_queued", norm.title()))
        return t(key, fallback)

    def _on_download_progress(self, asset_key: str, bytes_done: int, total_bytes: int) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        pbar = self._queue_progress_bars.get(asset_key)
        if pbar is not None and _is_qt_valid(pbar) and total_bytes > 0:
            pct = max(0, min(100, round(bytes_done * 100.0 / total_bytes)))
            pbar.setValue(pct)

    def _on_download_status(self, asset_key: str, status: str, detail: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        row_idx = self._queue_rows.get(asset_key)
        if row_idx is None or row_idx >= self.queue_table.rowCount():
            return
        item = self.queue_table.item(row_idx, 4)
        if item is not None:
            norm = status.strip().lower()
            item.setData(Qt.ItemDataRole.UserRole, norm)
            item.setText(self._localized_status(norm))
            if detail:
                item.setToolTip(detail)
            self._apply_status_item_color(item, norm)

    def _apply_status_item_color(self, item: QTableWidgetItem, norm_status: str) -> None:
        _, tokens = self._active_theme_and_tokens()
        if norm_status in ("completed", "done"):
            item.setForeground(QColor(tokens["success"]))
        elif norm_status == "failed":
            item.setForeground(QColor(tokens["danger"]))
        elif norm_status in ("cancelled", "paused", "skipped"):
            item.setForeground(QColor(tokens["warn"]))
        elif norm_status in ("downloading", "processing", "postprocessing"):
            item.setForeground(QColor(tokens["info"]))
        else:
            item.setForeground(QColor(tokens["text"]))

    def _on_download_item_done(self, result: object) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        asset = getattr(result, "asset", None)
        if asset is not None:
            key = _asset_key(asset)
        else:
            url = str(getattr(result, "url", "") or "")
            key = next((k for k, a in self._queue_assets.items() if getattr(a, "url", "") == url), url)
        row_idx = self._queue_rows.get(key)
        if row_idx is None or row_idx >= self.queue_table.rowCount():
            return

        status = str(getattr(result, "status", "completed") or "completed").strip().lower()
        out_str = str(getattr(result, "output_path", "") or "")
        err_str = str(getattr(result, "error", "") or getattr(result, "skipped_reason", "") or "")
        w = int(getattr(result, "width", 0) or 0)
        h = int(getattr(result, "height", 0) or 0)
        if w > 0 and h > 0:
            res_item = self.queue_table.item(row_idx, 2)
            if res_item is not None:
                res_item.setText(f"{w}x{h}")

        status_item = self.queue_table.item(row_idx, 4)
        if status_item is not None:
            status_item.setData(Qt.ItemDataRole.UserRole, status)
            status_item.setText(self._localized_status(status))
            if err_str:
                status_item.setToolTip(err_str)
            self._apply_status_item_color(status_item, status)

        pbar = self._queue_progress_bars.get(key)
        if pbar is not None and _is_qt_valid(pbar):
            if status in ("completed", "done"):
                pbar.setValue(100)

        if out_str:
            out_path = Path(out_str)
            self._queue_outputs[key] = out_path
            reveal_btn = self.queue_table.cellWidget(row_idx, 6)
            if isinstance(reveal_btn, QPushButton):
                reveal_btn.setEnabled(out_path.exists())
        self.refresh_viewer_integration()

    def _on_download_batch_finished(self, results: list[object]) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._download_active = False
        self._paused = False
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText(t("images.pause_btn", "Pause"))
        self.cancel_btn.setEnabled(False)
        self._update_selection_summary()
        ok_cnt = sum(1 for r in results if str(getattr(r, "status", "")).lower() in ("completed", "done"))
        skip_cnt = sum(1 for r in results if str(getattr(r, "status", "")).lower() == "skipped")
        fail_cnt = sum(1 for r in results if str(getattr(r, "status", "")).lower() == "failed")
        self._append_log(
            f"[Images] Batch finished: {ok_cnt} completed, {skip_cnt} skipped, {fail_cnt} failed."
        )

    def _on_download_failed(self, err: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        self._download_active = False
        self._paused = False
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText(t("images.pause_btn", "Pause"))
        self.cancel_btn.setEnabled(False)
        self._update_selection_summary()
        self._append_log(f"[Images][ERROR] Download batch error: {err}")

    def _on_download_worker_finished(self, worker: _ImageDownloadWorker) -> None:
        if self._download_worker is worker:
            self._download_worker = None
            self._download_active = False
        if _is_qt_valid(worker):
            worker.deleteLater()
        if not self._shutting_down and _is_qt_valid(self):
            self._update_selection_summary()

    def _toggle_pause_resume(self) -> None:
        if self._download_worker is None or not self._download_worker.isRunning():
            return
        self._paused = not self._paused
        if self._paused:
            self._download_worker.pause()
            self.pause_btn.setText(t("images.resume_btn", "Resume"))
        else:
            self._download_worker.resume()
            self.pause_btn.setText(t("images.pause_btn", "Pause"))

    def _cancel_downloads(self) -> None:
        if self._download_worker is None or not self._download_worker.isRunning():
            return
        self._download_worker.cancel()

    def clear_queue(self) -> None:
        """Clear non-active rows from the image download queue table."""
        worker_active = bool(self._download_worker is not None and self._download_worker.isRunning())
        for row_idx in range(self.queue_table.rowCount() - 1, -1, -1):
            matched_key = next((k for k, r in self._queue_rows.items() if r == row_idx), None)
            if worker_active and matched_key is not None:
                status_item = self.queue_table.item(row_idx, 4)
                role = str(status_item.data(Qt.ItemDataRole.UserRole) or "").strip().lower() if status_item else ""
                if role in ("downloading", "queued", "paused", "processing", "postprocessing"):
                    continue
            self.queue_table.removeRow(row_idx)
            if matched_key is not None:
                self._queue_rows.pop(matched_key, None)
                self._queue_assets.pop(matched_key, None)
                self._queue_progress_bars.pop(matched_key, None)
                self._queue_outputs.pop(matched_key, None)
                self._private_job_keys.discard(matched_key)
        self._reindex_queue_rows()
        self._update_queue_empty_state()
        self._update_bottom_tab_counts()
        self.refresh_viewer_integration()

    def _reindex_queue_rows(self) -> None:
        new_rows: dict[str, int] = {}
        for row_idx in range(self.queue_table.rowCount()):
            idx_item = self.queue_table.item(row_idx, 0)
            stored_key = str(idx_item.data(Qt.ItemDataRole.UserRole) or "") if idx_item is not None else ""
            if idx_item is not None:
                idx_item.setText(str(row_idx + 1))
            if stored_key and stored_key in self._queue_assets and stored_key not in new_rows:
                new_rows[stored_key] = row_idx
                continue
            file_item = self.queue_table.item(row_idx, 1)
            full_name = str(file_item.data(Qt.ItemDataRole.UserRole) or "") if file_item else ""
            for key, asset in self._queue_assets.items():
                if key not in new_rows and _asset_filename(asset) == full_name:
                    new_rows[key] = row_idx
                    break
        self._queue_rows = new_rows

    def _on_queue_section_resized(self, logical_index: int, _old: int, _new: int) -> None:
        if logical_index == 1:
            self._re_elide_queue_filenames()

    def _re_elide_queue_filenames(self) -> None:
        if not hasattr(self, "queue_table") or not _is_qt_valid(self.queue_table):
            return
        col_w = max(90, self.queue_table.columnWidth(1) - 12)
        fm = QFontMetrics(self.queue_table.font())
        for row_idx in range(self.queue_table.rowCount()):
            item = self.queue_table.item(row_idx, 1)
            if item is None:
                continue
            full_name = str(item.data(Qt.ItemDataRole.UserRole) or item.text())
            if full_name:
                item.setText(fm.elidedText(full_name, Qt.TextElideMode.ElideMiddle, col_w))

    def _switch_bottom_tab(self, index: int) -> None:
        idx = 1 if int(index) == 1 else 0
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.set_current_tab(idx)

    def _on_panel_log_cleared(self) -> None:
        self._log_count = 0

    def _update_queue_empty_state(self) -> None:
        empty = self.queue_table.rowCount() == 0
        self.queue_empty_overlay.setVisible(empty)
        self.clear_queue_btn.setEnabled(not empty)

    def _update_bottom_tab_counts(self) -> None:
        q_count = self.queue_table.rowCount()
        if hasattr(self, "queue_log_panel"):
            self._log_count = self.queue_log_panel.log_count()
            self.queue_log_panel.set_queue_count(q_count)
            self.queue_log_panel.set_log_count(self._log_count)

    def _append_log(self, message: str) -> None:
        if self._shutting_down or not _is_qt_valid(self):
            return
        if hasattr(self, "queue_log_panel"):
            self.queue_log_panel.append_log(str(message))
            self._log_count = self.queue_log_panel.log_count()
        else:
            self.log_box.appendPlainText(str(message))
            self._log_count += 1
        self._update_bottom_tab_counts()

    # --- Resize, Theme & Localization ---

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "assets_scroll") and _is_qt_valid(self.assets_scroll):
            self._update_grid_columns_for_width(self.assets_scroll.viewport().width())
        self._re_elide_queue_filenames()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if hasattr(self, "assets_scroll") and _is_qt_valid(self.assets_scroll):
            self._update_grid_columns_for_width(self.assets_scroll.viewport().width())
        self._re_elide_queue_filenames()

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

    def refresh_theme(self, theme=None) -> None:
        """Synchronize icons, asset cards, badges, queue colors, and combo popups."""
        if getattr(self, "_applying_theme", False) or not _is_qt_valid(self):
            return
        self._applying_theme = True
        try:
            resolved, tokens = self._active_theme_and_tokens(theme)

            self.paste_urls_btn.setIcon(themed_icon("paste", theme=resolved, color=tokens["text"], size=13))
            self.clear_urls_btn.setIcon(themed_icon("trash", theme=resolved, color=tokens["text"], size=14))
            self.browse_dir_btn.setIcon(themed_icon("folder", theme=resolved, color=tokens["text"], size=14))
            dl_icon_color = tokens["accent_fg"] if self.download_btn.isEnabled() else tokens["muted"]
            self.download_btn.setIcon(themed_icon("download", theme=resolved, color=dl_icon_color, size=16))
            self.pause_btn.setIcon(themed_icon("pause", theme=resolved, color=tokens["text"], size=15))
            self.cancel_btn.setIcon(themed_icon("cancel", theme=resolved, color=tokens["text"], size=15))
            self.open_folder_btn.setIcon(themed_icon("folder", theme=resolved, color=tokens["text"], size=15))
            if hasattr(self, "open_in_viewer_btn") and _is_qt_valid(self.open_in_viewer_btn):
                self.open_in_viewer_btn.setIcon(
                    themed_icon("preview", theme=resolved, color=tokens["text"], size=14)
                )
            self.clear_queue_btn.setIcon(themed_icon("trash", theme=resolved, color=tokens["text"], size=14))
            self.assets_empty_icon.setPixmap(
                themed_icon("images", theme=resolved, color=tokens["muted"], size=36).pixmap(QSize(36, 36))
            )
            self._style_tier_badge(resolved)

            for card in self._asset_cards.values():
                if _is_qt_valid(card):
                    card.refresh_theme(resolved)

            for row_idx in range(self.queue_table.rowCount()):
                status_item = self.queue_table.item(row_idx, 4)
                if status_item is not None:
                    role = str(status_item.data(Qt.ItemDataRole.UserRole) or "queued").lower()
                    self._apply_status_item_color(status_item, role)
                reveal_btn = self.queue_table.cellWidget(row_idx, 6)
                if isinstance(reveal_btn, QPushButton):
                    reveal_btn.setIcon(themed_icon("external_link", theme=resolved, color=tokens["text"], size=13))

            if hasattr(self, "queue_log_panel"):
                self.queue_log_panel.refresh_theme(resolved)
            self._sync_private_mode_cards()
            sync_widget_tree_palettes(self, resolved)
        finally:
            self._applying_theme = False

    def retranslate_ui(self) -> None:
        """Retranslate all Images workspace labels and controls using active locale."""
        if not _is_qt_valid(self):
            return
        self.url_title_lbl.setText(t("images.url_card_title", "Image & Gallery URLs"))
        self.paste_urls_btn.setText(t("images.paste_btn", "Paste"))
        self.clear_urls_btn.setText(t("images.clear_btn", "Clear"))
        self.url_input.setPlaceholderText(
            t(
                "images.url_placeholder",
                "https://example.com/gallery\nhttps://pbs.twimg.com/media/...\nhttps://site.com/photo.dng",
            )
        )

        self.assets_title_lbl.setText(t("images.assets_title", "Discovered Assets"))
        self._set_tier_badge(self._tier_badge_key, self._tier_badge_text)
        self.select_all_btn.setText(t("images.select_all", "Select All"))
        self.select_none_btn.setText(t("images.select_none", "None"))
        self._sync_assets_empty_state()

        self.options_title_lbl.setText(t("images.options_title", "Download & Output"))
        self.engine_lbl.setText(t("images.engine_lbl", "Extraction Engine"))
        for idx, (_key, loc_key, fallback) in enumerate(_ENGINE_CHOICES):
            if idx < self.engine_combo.count():
                localized = t(loc_key, fallback)
                if localized in _LEGACY_ENGINE_TEXTS:
                    localized = fallback
                self.engine_combo.setItemText(idx, localized)

        self.save_as_lbl.setText(t("images.save_as_lbl", "Save As"))
        for idx, (_key, loc_key, fallback) in enumerate(_SAVE_AS_CHOICES):
            if idx < self.save_as_combo.count():
                self.save_as_combo.setItemText(idx, t(loc_key, fallback))

        self.min_res_lbl.setText(t("images.min_res_lbl", "Min Resolution Filter"))
        for idx, (_key, loc_key, fallback) in enumerate(_MIN_RES_CHOICES):
            if idx < self.min_res_combo.count():
                self.min_res_combo.setItemText(idx, t(loc_key, fallback))

        self.folder_struct_lbl.setText(t("images.folder_struct_lbl", "Folder Structure"))
        for idx, (_key, loc_key, fallback) in enumerate(_FOLDER_STRUCTURES):
            if idx < self.folder_struct_combo.count():
                self.folder_struct_combo.setItemText(idx, t(loc_key, fallback))

        self.streams_lbl.setText(t("images.streams_lbl", "Parallel Streams"))
        self.save_to_lbl.setText(t("images.save_to_lbl", "Save To"))
        self.browse_dir_btn.setText(t("settings.browse", "Browse…"))
        self.strip_exif_lbl.setText(t("images.strip_exif_lbl", "Strip EXIF & GPS metadata"))
        self.strip_exif_toggle.setAccessibleName(t("images.strip_exif_lbl", "Strip EXIF & GPS metadata"))
        self.dedupe_lbl.setText(t("images.dedupe_lbl", "Deduplicate via SHA-256"))
        self.dedupe_toggle.setAccessibleName(t("images.dedupe_lbl", "Deduplicate via SHA-256"))

        self.pause_btn.setText(
            t("images.resume_btn", "Resume") if self._paused else t("images.pause_btn", "Pause")
        )
        self.cancel_btn.setText(t("images.cancel_btn", "Cancel"))
        self.open_folder_btn.setText(t("images.open_folder_btn", "Open Folder"))
        if hasattr(self, "open_in_viewer_btn") and _is_qt_valid(self.open_in_viewer_btn):
            self.open_in_viewer_btn.setText(t("images.open_in_viewer", "Open in GGU Viewer"))
        self.clear_queue_btn.setText(t("images.clear_queue_btn", "Clear Queue"))

        self.queue_table.setHorizontalHeaderLabels([
            t("images.col_idx", "#"),
            t("images.col_file", "File"),
            t("images.col_resolution", "Resolution"),
            t("images.col_engine", "Engine"),
            t("images.col_status", "Status"),
            t("images.col_progress", "Progress"),
            t("images.col_output", "Output"),
        ])
        for row_idx in range(self.queue_table.rowCount()):
            status_item = self.queue_table.item(row_idx, 4)
            if status_item is not None:
                role = str(status_item.data(Qt.ItemDataRole.UserRole) or "queued").lower()
                status_item.setText(self._localized_status(role))
            reveal_btn = self.queue_table.cellWidget(row_idx, 6)
            if isinstance(reveal_btn, QPushButton):
                reveal_btn.setText(t("images.reveal", "Reveal"))

        self.queue_empty_title_lbl.setText(t("images.queue_empty_title", "Queue is empty"))
        self.queue_empty_hint_lbl.setText(
            t("images.queue_empty_hint", "Scan media URLs above and click Download to begin")
        )

        self._update_options_summary()
        self._update_selection_summary()
        if hasattr(self, "queue_log_panel"):
            q_lbl = t("images.tab_queue_base", "Download Queue")
            l_lbl = t("images.tab_log_base", "Log Stream")
            self.queue_log_panel.set_tab_labels(q_lbl, l_lbl)
            self.queue_log_panel.retranslate_ui()
        self._update_bottom_tab_counts()

    def shutdown(self) -> None:
        """Stop scan/download/thumbnail pools cleanly on window close."""
        self._shutting_down = True
        if hasattr(self, "_scan_debounce_timer") and _is_qt_valid(self._scan_debounce_timer):
            self._scan_debounce_timer.stop()
        if getattr(self, "_cache_policy_connected", False) and self._cache_policy is not None:
            self._cache_policy_connected = False
            try:
                self._cache_policy.mode_changed.disconnect(self._on_cache_mode_changed)
            except (RuntimeError, TypeError):
                pass
        self._thumb_cancel_event.set()
        self._scan_cancel_event.set()
        self._download_cancel_event.set()
        if self._download_worker is not None and _is_qt_valid(self._download_worker) and self._download_worker.isRunning():
            self._download_worker.cancel()
            detach_running_worker(self._download_worker, grace_ms=2500)
        for scan_w in tuple(self._active_scan_workers | ({self._scan_worker} if self._scan_worker is not None else set())):
            if scan_w is not None and _is_qt_valid(scan_w) and scan_w.isRunning():
                detach_running_worker(scan_w, grace_ms=1500)
        self._active_scan_workers.clear()
        self._scan_worker = None
        self._thumb_pool.waitForDone(1500)
        self._ram_thumbnails.clear()
        if self._is_private_mode():
            self.clear_private_session_state()


__all__ = ["ImagesWorkspaceWidget"]
