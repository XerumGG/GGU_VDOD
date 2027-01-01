"""Section 10 Verification Gate tests for AMEBA Studio v3.2."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import pytest
from PySide6.QtCore import QEasingCurve, QEvent, QRect, QSize, Qt, QVariantAnimation
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QSystemTrayIcon,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


def _make_isolated_window(qt_app, tmp_path, *, settings=None, persist_settings=False):
    from ggu_vdod.config import manager
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    cfg_dir = tmp_path / "GGU_VDOD"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"
    isolated_mgr = manager.SettingsManager()
    base_settings = {"last_update_check": 9999999999}
    if settings:
        base_settings.update(settings)
    with patch.dict(os.environ, {"LOCALAPPDATA": str(tmp_path)}), \
            patch("ggu_vdod.config.paths.get_config_dir", return_value=str(cfg_dir)), \
            patch("ggu_vdod.config.paths.CONFIG_DIR", str(cfg_dir)), \
            patch("ggu_vdod.config.paths.CONFIG_FILE", str(cfg_file)), \
            patch("ggu_vdod.config.store.CONFIG_DIR", str(cfg_dir)), \
            patch("ggu_vdod.config.store.CONFIG_FILE", str(cfg_file)), \
            patch("ggu_vdod.config.store.HISTORY_FILE", str(hist_file)), \
            patch("ggu_vdod.config.manager.settings_manager", isolated_mgr), \
            patch("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr), \
            patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
            patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(settings=base_settings, persist_settings=persist_settings)
        timer = getattr(win, "_scheduled_update_timer", None)
        if timer is not None:
            timer.stop()
        return win


def _cleanup_window(win, qt_app):
    try:
        qt_app.removeEventFilter(win)
    except Exception:
        pass
    try:
        win.force_close()
        win.deleteLater()
    except RuntimeError:
        pass
    qt_app.sendPostedEvents(None, int(QEvent.Type.DeferredDelete))
    qt_app.processEvents()
    qt_app.processEvents()


def test_center_on_screen_and_88pct_clamping(qt_app, tmp_path):
    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win.move(25, 25)
        win.resize(900, 500)
        win.show()
        qt_app.processEvents()

        win.center_on_screen()
        qt_app.processEvents()

        screen = win.screen() or QApplication.primaryScreen()
        assert screen is not None
        avail = screen.availableGeometry()
        frame = win.frameGeometry()
        assert abs(frame.center().x() - avail.center().x()) <= 2
        assert abs(frame.center().y() - avail.center().y()) <= 2

        # Verify 88% clamping + strict centering on a standard 1920x1040 availableGeometry
        mock_screen = MagicMock()
        mock_avail = QRect(0, 0, 1920, 1040)
        mock_screen.availableGeometry.return_value = mock_avail
        with patch.object(win, "screen", return_value=mock_screen):
            win.resize(1900, 1020)
            win.center_on_screen()
            qt_app.processEvents()
        assert win.width() == int(1920 * 0.88)
        assert win.height() == int(1040 * 0.88)
        clamped_frame = win.frameGeometry()
        assert abs(clamped_frame.center().x() - mock_avail.center().x()) <= 1
        assert abs(clamped_frame.center().y() - mock_avail.center().y()) <= 1
    finally:
        _cleanup_window(win, qt_app)


def test_shell_sidebar_order_titlebar_and_status_bar(qt_app, tmp_path):
    from ggu_vdod.core import version as version_mod
    from ggu_vdod.core.version import STATUS_BUILD_LABEL

    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win.resize(1280, 760)
        win.show()
        qt_app.processEvents()

        rail = win.nav_rail
        # Bottom-left sidebar: Settings (advanced_btn) sits cleanly at the bottom with no account button
        assert not hasattr(rail, "account_btn")
        assert not hasattr(win, "account_pill_btn")
        assert rail.layout().itemAt(rail.layout().count() - 1).widget() is rail.advanced_btn
        for btn in (rail.downloader_btn, rail.images_btn, rail.sessions_btn, rail.converter_btn):
            assert btn.y() < rail.advanced_btn.y()
        # Zero ready dots in sidebar
        assert not hasattr(rail, "ffmpeg_dot")
        assert not hasattr(rail, "ffmpeg_label")
        assert not hasattr(rail, "image_engine_dot")
        assert not hasattr(rail, "image_engine_label")
        # Hidden Test Inbox unless AMEBA_DEV_UI=1
        assert rail.inbox_btn.isVisible() is False
        with patch.dict(os.environ, {"AMEBA_DEV_UI": "1"}):
            rail._sync_developer_visibility()
            qt_app.processEvents()
            assert rail.inbox_btn.isVisible() is True
        rail._sync_developer_visibility()
        qt_app.processEvents()
        assert rail.inbox_btn.isVisible() is False

        # Icon-only Incognito top-bar toggle
        assert win.private_mode_btn.text() == ""
        assert win.private_mode_btn.size() == QSize(32, 28)
        assert not win.private_mode_btn.icon().isNull()

        # Text-only Theme combo with unclipped names
        tc = win.title_bar.theme_combo
        for i in range(tc.count()):
            assert tc.itemIcon(i).isNull()
        assert tc.width() >= tc.sizeHint().width()
        fm = tc.fontMetrics()
        for name in ("Natural Green", "Midnight Blue"):
            assert tc.findText(name) >= 0
            assert tc.width() >= fm.horizontalAdvance(name) + 32

        # Bottom status bar
        bar = win.transfer_status
        assert bar.height() == 32
        expected_status_label = f"#{version_mod.BUILD:03d} dev build v{version_mod.PACKAGE_VERSION}"
        assert STATUS_BUILD_LABEL == expected_status_label
        assert bar.version_label.text() == STATUS_BUILD_LABEL
        assert bar.progress.minimumWidth() >= 240
        assert bar.progress.width() >= 240
        assert not hasattr(win, "private_mode_indicator")
    finally:
        _cleanup_window(win, qt_app)


def test_388px_inspectors_and_single_row_queue_log_panels(qt_app, tmp_path):
    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win.resize(1360, 820)
        win.show()
        qt_app.processEvents()

        # 388px right inspector across Downloader, Images, Sessions (+ Converter options/target preserved)
        assert win.options_card.width() == 388
        assert win.images_widget.options_card.width() == 388
        assert win.account_widget.options_card.width() == 388

        # Single-row QueueAndLogPanel across Downloader, Images, Converter
        panels = (
            (0, win.queue_log_panel),
            (4, win.images_widget.queue_log_panel),
            (3, win.converter_widget.queue_log_panel),
        )
        for page_idx, panel in panels:
            win.set_active_page(page_idx)
            qt_app.processEvents()
            assert panel.header_widget.height() == 38
            assert abs(panel.tab_bar_frame.y() - panel.toolbar_stack.y()) <= 4
            panel.set_current_tab(0)
            qt_app.processEvents()
            assert panel.toolbar_stack.currentWidget() is panel.queue_toolbar_page
            panel.set_current_tab(1)
            qt_app.processEvents()
            assert panel.toolbar_stack.currentWidget() is panel.log_toolbar_page
            for btn in (
                panel.log_filter_all_btn,
                panel.log_filter_simple_btn,
                panel.log_filter_details_btn,
                panel.log_filter_errors_btn,
                panel.copy_log_btn,
                panel.clear_log_btn,
            ):
                assert btn.isVisible()
            panel.set_current_tab(0)
    finally:
        _cleanup_window(win, qt_app)


def test_ctrl_n_clears_urls_queue_previews_and_logs_across_all_3_workspaces(qt_app, tmp_path):
    from ggu_vdod.image_downloader.models import ImageAsset

    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win.resize(1360, 820)
        win.show()
        qt_app.processEvents()

        # 1. Downloader Ctrl+N
        win.set_active_page(0)
        win.url_text.setPlainText("https://www.youtube.com/watch?v=abc123")
        win._queue_reset([("Sample", "https://www.youtube.com/watch?v=abc123")])
        win.queue_log_panel.append_log("[INFO] Downloader sample log")
        assert win.queue_log_panel.log_count() > 0

        win._new_link_list()
        qt_app.processEvents()
        assert win.url_text.toPlainText() == ""
        assert win.queue_table.rowCount() == 0
        assert win.queue_log_panel.queue_count() == 0
        assert win.queue_log_panel.log_count() == 0
        assert win.log_box.toPlainText() == ""
        assert win.transfer_status.status_label.text() == "Workspace cleared"

        # 2. Images Ctrl+N
        iw = win.images_widget
        win.set_active_page(4)
        iw.url_input.setPlainText("https://example.com/gallery")
        iw._scan_debounce_timer.stop()
        iw.set_discovered_assets([ImageAsset(url="https://example.com/a.jpg", filename="a.jpg")])
        iw._upsert_queue_row(iw._assets[0])
        iw.queue_log_panel.append_log("[INFO] Images sample log")
        assert iw.queue_log_panel.log_count() > 0

        win._new_link_list()
        qt_app.processEvents()
        assert iw.url_input.toPlainText() == ""
        assert len(iw._assets) == 0
        assert iw.queue_table.rowCount() == 0
        assert iw.queue_log_panel.log_count() == 0
        assert iw.log_box.toPlainText() == ""

        # 3. Converter Ctrl+N
        cw = win.converter_widget
        win.set_active_page(3)
        sample_file = tmp_path / "clip.txt"
        sample_file.write_text("hello", encoding="utf-8")
        cw.stage_files([sample_file])
        cw.queue_log_panel.append_log("[INFO] Converter sample log")
        assert cw.queue_log_panel.log_count() > 0

        win._new_link_list()
        qt_app.processEvents()
        assert len(cw._staged_paths) == 0
        assert cw.queue_table.rowCount() == 0
        assert cw.queue_log_panel.log_count() == 0
        assert cw.log_box.toPlainText() == ""
    finally:
        _cleanup_window(win, qt_app)


def test_user_cancelled_download_never_fires_corrupt_stream_or_alert(qt_app, tmp_path):
    from ggu_vdod.download.engine import DownloadCancelled, DownloadEngine

    events: list[tuple[str, tuple]] = []
    engine = DownloadEngine(
        {"output_dir": str(tmp_path), "write_archive": False},
        log=lambda msg: events.append(("log", (msg,))),
        error=lambda *args: events.append(("error", args)),
        on_item_finished=lambda *args: events.append(("item_finished", args)),
    )

    part_file = tmp_path / "partial.mp4.part"
    part_file.write_bytes(b"partial-bytes")
    engine.cancel()
    assert engine.cancelled() is True
    with pytest.raises(DownloadCancelled):
        engine._verify_integrity(str(part_file))
    assert not any("ERR_CORRUPT_STREAM" in str(ev) for ev in events)

    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win._last_run_cancelled = True
        win._on_worker_log_emitted("[ERROR] Stream file was missing or empty (ERR_CORRUPT_STREAM)")
        win._queue_error_alert("https://example.com/v", "Stream file was missing or empty (ERR_CORRUPT_STREAM)")
        qt_app.processEvents()
        assert win._active_error_alert is None
        assert "ERR_CORRUPT_STREAM" not in win.log_box.toPlainText()
    finally:
        _cleanup_window(win, qt_app)


def test_error_diagnostics_classifications_and_alert_dialog_min_width(qt_app):
    from ggu_vdod.core.error_diagnostics import diagnose_error
    from ggu_vdod.ui.qt.dialogs import ErrorAlertDialog

    cases = [
        ("HTTP Error 403: Forbidden", "ERR_HTTP_FORBIDDEN", "http_platform"),
        ("HTTP Error 429: Too Many Requests", "ERR_RATE_LIMITED_429", "http_platform"),
        ("getaddrinfo failed [Errno 11001]", "ERR_NET_DISCONNECTED", "network"),
        ("Network is unreachable: device is offline", "ERR_NET_DISCONNECTED", "network"),
        ("OSError: [Errno 28] No space left on device", "ERR_DISK_FULL", "filesystem"),
        ("This video is DRM protected", "ERR_DRM_PROTECTED", "http_platform"),
        ("h264_nvenc: cannot load nvcuda.dll", "ERR_GPU_ENCODER_UNSUPPORTED", "tooling_media"),
        ("ffmpeg not found in PATH", "ERR_FFMPEG_MISSING", "tooling_media"),
        ("gallery-dl not found on system", "ERR_TOOL_MISSING", "tooling_media"),
    ]
    for msg, expected_code, expected_cat in cases:
        diag = diagnose_error(msg, engine="yt-dlp", exit_code=1, url="https://example.com/watch?v=1")
        assert diag.code == expected_code, f"{msg!r} -> {diag.code}"
        assert diag.category == expected_cat, f"{msg!r} -> {diag.category}"
        assert diag.root_cause.strip() != ""
        assert diag.recovery_action.strip() != ""

    gpu_diag = diagnose_error(
        "h264_nvenc: cannot load nvcuda.dll",
        engine="ffmpeg",
        exit_code=1,
        stderr="Error initializing output stream -- h264_nvenc",
        path="C:\\out\\video.mp4",
    )
    assert gpu_diag.can_fallback_cpu_x264 is True
    assert gpu_diag.action_type == "fallback_cpu_x264"
    assert gpu_diag.technical.engine == "ffmpeg"
    assert gpu_diag.technical.exit_code == 1

    dlg = ErrorAlertDialog(gpu_diag)
    try:
        dlg.show()
        qt_app.processEvents()
        assert dlg.minimumWidth() >= 520
        assert dlg.width() >= 520
        assert dlg.details_toggle_btn.width() >= dlg.details_toggle_btn.sizeHint().width()
        assert dlg.action_btn is not None
        assert dlg.action_btn.width() >= dlg.action_btn.sizeHint().width()
        assert dlg.fallback_cpu_btn is not None
        assert dlg.close_btn.width() >= dlg.close_btn.sizeHint().width()
    finally:
        dlg.close()
        dlg.deleteLater()
        qt_app.processEvents()


def test_images_enter_key_artstation_json_loading_http_error_and_engine_labels(qt_app, tmp_path):
    from ggu_vdod.image_downloader import extractors
    from ggu_vdod.image_downloader.models import ImageDownloadOptions

    # 1. ArtStation JSON URL resolution & realistic browser headers
    payload = {
        "title": "Cyberpunk Alley",
        "cover_url": "https://cdna.artstation.com/p/assets/covers/000/111/222/large/cover.jpg",
        "assets": [
            {
                "asset_type": "image",
                "has_image": True,
                "image_url": "https://cdna.artstation.com/p/assets/images/images/000/111/222/4k/scene.jpg?1700000",
                "width": 3840,
                "height": 2160,
            }
        ],
    }
    captured_reqs: list[tuple[str, str]] = []

    def _fake_fetch_json(api_url, options, *, referer=""):
        captured_reqs.append((api_url, referer))
        return payload

    with patch.object(extractors, "_fetch_json_sync", side_effect=_fake_fetch_json):
        assets = extractors._extract_artstation_artwork(
            "https://www.artstation.com/artwork/xYz123",
            ImageDownloadOptions(),
            None,
            None,
        )
    assert len(assets) >= 1
    assert captured_reqs[0][0] == "https://www.artstation.com/projects/xYz123.json"
    assert "artstation.com/artwork/xYz123" in captured_reqs[0][1]
    req_hdrs = extractors._build_browser_headers(
        "https://www.artstation.com/projects/xYz123.json",
        ImageDownloadOptions(),
        referer=captured_reqs[0][1],
    )
    assert "Mozilla/5.0" in req_hdrs.get("User-Agent", "")
    assert "Accept" in req_hdrs and "Accept-Language" in req_hdrs and "Referer" in req_hdrs

    # 2. Images UI: Enter key doesn't switch tabs, clean engine labels, Loading... & inline HTTP error
    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win.resize(1360, 820)
        win.show()
        win.nav_rail.images_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentWidget() is win.images_widget

        iw = win.images_widget
        engine_labels = [iw.engine_combo.itemText(i) for i in range(iw.engine_combo.count())]
        assert engine_labels == [
            "Auto (Recommended)",
            "Gallery Extractor",
            "Web & CDN Un-Resizer",
            "Cover & Thumbnails",
        ]

        # Pressing Enter/Return inside url_input never switches tabs
        iw.url_input.setFocus()
        ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier, "\r")
        QApplication.sendEvent(iw.url_input, ev)
        qt_app.processEvents()
        assert win.page_stack.currentWidget() is win.images_widget

        # Loading... state & inline HTTP error state
        iw._is_scanning = True
        iw._sync_assets_empty_state()
        assert iw.assets_empty_title.text() == "Loading..."

        iw._is_scanning = False
        iw._scan_error_reason = "HTTP 403 Forbidden — site blocked automated request"
        iw._sync_assets_empty_state()
        assert "403 Forbidden" in iw.assets_empty_hint.text()
    finally:
        _cleanup_window(win, qt_app)


def test_zero_magenta_anywhere_in_src_and_radial_incognito_transition(qt_app, tmp_path):
    from ggu_vdod.ui.qt.main_window import RadialThemeTransitionOverlay

    # 1. Zero #d900ff occurrences anywhere in src/ggu_vdod/
    hits: list[str] = []
    for path in (SOURCE_ROOT / "ggu_vdod").rglob("*"):
        if not path.is_file() or path.suffix.lower() not in (".py", ".json", ".qss", ".svg", ".txt", ".md"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "#d900ff" in text.lower():
            hits.append(str(path.relative_to(PROJECT_ROOT)))
    assert hits == [], f"Forbidden #d900ff found in: {hits}"

    # 2. RadialThemeTransitionOverlay spawns on Incognito toggle with zero purple banner
    win = _make_isolated_window(qt_app, tmp_path)
    try:
        win.resize(1280, 780)
        win.show()
        qt_app.processEvents()

        # Incognito transition spawns RadialThemeTransitionOverlay and zero purple banner
        assert not hasattr(win, "private_mode_indicator")
        assert not hasattr(win, "incognito_banner")
        win.private_mode_btn.setChecked(True)
        qt_app.processEvents()
        overlay = getattr(win, "_theme_transition_overlay", None)
        assert isinstance(overlay, RadialThemeTransitionOverlay)
        assert isinstance(overlay._anim, QVariantAnimation)
        assert 360 <= overlay._anim.duration() <= 400
        assert overlay._anim.easingCurve().type() == QEasingCurve.Type.OutCubic
        assert "#d900ff" not in qt_app.styleSheet().lower()
        win.private_mode_btn.setChecked(False)
        qt_app.processEvents()
    finally:
        from ggu_vdod.core.cache_policy import reset_cache_policy_for_tests

        _cleanup_window(win, qt_app)
        reset_cache_policy_for_tests()
