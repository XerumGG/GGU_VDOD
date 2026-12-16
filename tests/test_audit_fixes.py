"""Regression tests for full-stack code, UI/UX, and functional audit fixes."""

from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import threading
from unittest.mock import patch

import pytest
from PIL import Image
from PySide6.QtCore import Qt

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from ggu_vdod.ui.qt.application import create_qt_application

    return create_qt_application([])


def test_image_downloader_postprocess_handles_cross_drive_staging(tmp_path):
    """Ensure ImageDownloader stages .part -> temp_dir via shutil.move (safe across drives)."""
    from ggu_vdod.image_downloader.downloader import ImageDownloader
    from ggu_vdod.image_downloader.models import ImageAsset, ImageDownloadOptions

    buf = io.BytesIO()
    im = Image.new("RGB", (64, 48), (10, 120, 200))
    exif = im.getexif()
    exif[271] = "AuditCam"
    im.save(buf, format="JPEG", exif=exif)
    jpg_bytes = buf.getvalue()

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    opts = ImageDownloadOptions(
        output_dir=str(out_dir),
        save_as="png",
        strip_exif=True,
        dedupe_sha256=False,
    )
    asset = ImageAsset(url="https://example.com/photo.jpg", filename="photo.jpg", ext="jpg")
    dl = ImageDownloader(opts)

    def _fake_stream(url, headers, part_path, a, timeout, verify_ssl):
        part_path.write_bytes(jpg_bytes)
        import hashlib

        return hashlib.sha256(jpg_bytes).hexdigest(), "image/jpeg", len(jpg_bytes)

    real_replace = os.replace

    def _fail_if_cross_dir_replace(src, dst):
        if Path(src).parent != Path(dst).parent:
            raise OSError(17, "Invalid cross-device link", str(src), str(dst))
        return real_replace(src, dst)

    with (
        patch.object(dl, "_stream_to_part_urllib_sync", side_effect=_fake_stream),
        patch("ggu_vdod.image_downloader.downloader._has_module", return_value=False),
        patch("ggu_vdod.image_downloader.downloader.os.replace", side_effect=_fail_if_cross_dir_replace),
    ):
        results = dl.download_all_sync([asset], options=opts)

    assert len(results) == 1
    assert results[0].status == "completed", f"Unexpected error: {results[0].error}"
    out_path = Path(results[0].output_path)
    assert out_path.is_file() and out_path.suffix.lower() == ".png"


def test_gallery_dl_frozen_guard_prevents_recursive_exe_spawn():
    """In frozen PyInstaller builds without gallery-dl on PATH, never spawn [sys.executable, '-m', 'gallery_dl']."""
    from ggu_vdod.image_downloader.extractors import (
        _extract_tier1_gallery_dl,
        detect_image_engines,
    )
    from ggu_vdod.image_downloader.models import ImageDownloadOptions

    with (
        patch.object(sys, "frozen", True, create=True),
        patch("ggu_vdod.image_downloader.extractors.shutil.which", return_value=None),
        patch("ggu_vdod.image_downloader.extractors._has_module", return_value=True),
        patch("ggu_vdod.image_downloader.extractors.subprocess.Popen") as mock_popen,
    ):
        engines = detect_image_engines()
        assert engines["gallery_dl"] is False
        assets = _extract_tier1_gallery_dl(
            "https://example.com/gallery",
            ImageDownloadOptions(),
            threading.Event(),
            None,
        )
        assert assets == []
        mock_popen.assert_not_called()


def test_incognito_zero_disk_persistence_for_i18n_and_archive_db(qt_app, tmp_path):
    """Incognito mode writes zero files to config_dir (no config.json, no archive.db, no history)."""
    from ggu_vdod.config.paths import set_active_config_dir
    from ggu_vdod.core.cache_policy import CacheMode, reset_cache_policy_for_tests
    from ggu_vdod.download.engine import DownloadEngine
    from ggu_vdod.services.i18n import i18n
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    incog_cfg = tmp_path / "incognito_cfg"
    incog_cfg.mkdir(parents=True, exist_ok=True)
    set_active_config_dir(str(incog_cfg))
    policy = reset_cache_policy_for_tests(app_cache_dir=incog_cfg / "cache")
    policy.set_mode(CacheMode.PRIVATE)

    try:
        i18n.set_language("en", save_pref=True)
        assert not (incog_cfg / "config.json").exists()

        eng = DownloadEngine(settings={"archive_db_path": str(incog_cfg / "archive.db")})
        with eng._open_archive_db() as db:
            assert db is None
        assert not (incog_cfg / "archive.db").exists()

        with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
            win = QtMainWindow(settings={"last_update_check": 9999999999}, persist_settings=True)
        try:
            assert win.archive_db is None
            win._on_title_theme_selected("White")
            win._new_link_list()
        finally:
            win.force_close()
            win.deleteLater()
            qt_app.processEvents()

        leaked = [str(p.relative_to(incog_cfg)) for p in incog_cfg.rglob("*")]
        assert leaked == []
    finally:
        policy.set_mode(CacheMode.NORMAL)
        reset_cache_policy_for_tests()
        set_active_config_dir(None)


def test_images_widget_processing_status_and_duplicate_filename_reindex(qt_app):
    """Verify 'processing' status handling and duplicate-filename queue reindexing."""
    from ggu_vdod.image_downloader.models import ImageAsset
    from ggu_vdod.ui.qt.images_widget import ImagesWorkspaceWidget, _asset_key

    iw = ImagesWorkspaceWidget()
    try:
        a1 = ImageAsset(url="https://site1.test/dir/photo.jpg", filename="photo.jpg", ext="jpg")
        a2 = ImageAsset(url="https://site2.test/dir/photo.jpg", filename="photo.jpg", ext="jpg")
        k1, k2 = _asset_key(a1), _asset_key(a2)
        iw._upsert_queue_row(a1)
        iw._upsert_queue_row(a2)

        iw._on_download_status(k2, "processing", "Stripping EXIF")
        assert iw.queue_table.item(1, 4).data(Qt.ItemDataRole.UserRole) == "processing"
        assert iw._localized_status("processing") == iw._localized_status("postprocessing")

        # Mark row 0 completed and row 1 processing while active worker runs -> clear_queue preserves row 1
        iw._on_download_status(k1, "completed", "done")
        with patch.object(iw, "_download_worker", create=True) as mock_w:
            mock_w.isRunning.return_value = True
            iw.clear_queue()

        assert iw.queue_table.rowCount() == 1
        assert iw._queue_rows == {k2: 0}
    finally:
        iw.shutdown()
        iw.deleteLater()
        qt_app.processEvents()


def test_ui_polish_controls_theme_and_converter_fixes(qt_app, tmp_path):
    """Verify WA_Hover on AnimatedToggleSwitch, theme-aware status dot, QSS disabled primary, and converter drop zone/size dedup."""
    from ggu_vdod.converter.probe import FileProbeInfo
    from ggu_vdod.ui.qt.controls import AnimatedToggleSwitch
    from ggu_vdod.ui.qt.converter_widget import _ConverterDropZone, _StagedFileRow
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme
    from ggu_vdod.ui.qt.widgets import TransferStatusBar

    apply_theme(qt_app, THEME_PRESETS["White"])
    qss = qt_app.styleSheet()
    assert "QPushButton#primary:disabled" in qss
    assert "QLineEdit:disabled" in qss
    assert "QRadioButton::indicator" in qss

    sw = AnimatedToggleSwitch("Test")
    assert sw.testAttribute(Qt.WidgetAttribute.WA_Hover) is True
    sw.deleteLater()

    bar = TransferStatusBar()
    assert THEME_PRESETS["White"]["success"].lower() in bar.status_dot.styleSheet().lower()
    bar.shutdown()
    bar.deleteLater()

    dz = _ConverterDropZone()
    dz.set_compact(True)
    assert dz._compact is True
    dz.set_compact(False)
    assert dz._compact is False
    dz.deleteLater()

    dummy = tmp_path / "img.png"
    dummy.write_bytes(b"x" * 1536)
    probe = FileProbeInfo(
        path=dummy,
        filename="img.png",
        ext="PNG",
        category="Image",
        size_bytes=1536,
        size_text="1.5 KB",
        summary="160×90 · 1.5 KB",
    )
    row = _StagedFileRow(dummy, probe)
    assert row.meta_label.text().count("1.5 KB") == 1
    row.deleteLater()
    qt_app.processEvents()


def test_download_engine_private_mode_bypasses_injected_archive_db(tmp_path):
    """Private Mode must yield None from _open_archive_db even when an ArchiveDB was injected."""
    from ggu_vdod.core.archive_db import ArchiveDB
    from ggu_vdod.core.cache_policy import CacheMode, reset_cache_policy_for_tests
    from ggu_vdod.download.engine import DownloadEngine

    policy = reset_cache_policy_for_tests(app_cache_dir=tmp_path / "cache")
    db_path = tmp_path / "archive.db"
    db = ArchiveDB(db_path)
    try:
        policy.set_mode(CacheMode.PRIVATE)
        eng = DownloadEngine(settings={}, archive_db=db)
        with eng._open_archive_db() as active:
            assert active is None

        policy.set_mode(CacheMode.NORMAL)
        with eng._open_archive_db() as active:
            assert active is db
    finally:
        db.close()
        policy.set_mode(CacheMode.NORMAL)
        reset_cache_policy_for_tests()


def test_converter_multitable_sqlite_csv_blob_json_and_progress_scale(tmp_path):
    """Verify multi-table SQLite -> CSV yields a valid .zip, BLOB -> JSON succeeds, and 0..100 progress scales properly."""
    import json
    import sqlite3
    import zipfile

    from ggu_vdod.converter.graph import TraversionGraph
    from ggu_vdod.converter.handlers.database_handler import DatabaseHandler
    from ggu_vdod.converter.models import ConversionEdge
    from ggu_vdod.converter.pipeline import ConversionPipeline
    from ggu_vdod.converter.registry import get_default_registry

    db_file = tmp_path / "multi.sqlite"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute("CREATE TABLE users (id INTEGER, name TEXT, avatar BLOB)")
        conn.execute("INSERT INTO users VALUES (1, 'Ada', ?)", (b"\x89PNG\r\n",))
        conn.execute("CREATE TABLE orders (id INTEGER, item TEXT)")
        conn.execute("INSERT INTO orders VALUES (10, 'Book')")
        conn.commit()
    finally:
        conn.close()

    registry = get_default_registry()
    handler = DatabaseHandler()
    graph = TraversionGraph(max_hops=4)
    graph.add_edges(handler.discover_edges(registry))
    pipeline = ConversionPipeline(registry=registry, graph=graph)
    pipeline.register_handler(handler.id, handler)

    # 1. SQLite with BLOB -> JSON
    out_json = pipeline.execute(db_file, tmp_path / "out.json", src_ext="sqlite", dst_ext="json")
    assert out_json.is_file()
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert "users" in parsed and "orders" in parsed
    assert isinstance(parsed["users"][0]["avatar"], str)

    # 2. Multi-table SQLite -> CSV must materialize as .zip (not binary ZIP named .csv)
    out_csv_or_zip = pipeline.execute(db_file, tmp_path / "tables.csv", src_ext="sqlite", dst_ext="csv")
    assert out_csv_or_zip.suffix.lower() == ".zip"
    assert out_csv_or_zip.is_file()
    with zipfile.ZipFile(out_csv_or_zip, "r") as zf:
        assert set(zf.namelist()) == {"users.csv", "orders.csv"}

    # 3. 0..100 progress callback normalization (10 -> 10.0, 60 -> 60.0, not clamped to 100.0)
    class _PctHandler:
        id = "pct_dummy"

        def convert(self, ctx):
            ctx.progress_cb(10)
            ctx.progress_cb(60)
            ctx.dst_path.write_text("ok", encoding="utf-8")
            ctx.progress_cb(100)
            return ctx.dst_path

    g2 = TraversionGraph(max_hops=4)
    g2.add_edges([ConversionEdge("txt", "md", "pct_dummy", cost=1.0)])
    p2 = ConversionPipeline(registry=registry, graph=g2)
    p2.register_handler("pct_dummy", _PctHandler())
    src_txt = tmp_path / "a.txt"
    src_txt.write_text("hi", encoding="utf-8")
    seen_pcts: list[float] = []
    p2.execute(src_txt, tmp_path / "a.md", progress_cb=lambda pct, _lbl: seen_pcts.append(round(pct, 1)))
    assert 10.0 in seen_pcts and 60.0 in seen_pcts and 100.0 in seen_pcts


def test_run_cancellable_cli_cancels_and_times_out():
    """run_cancellable_cli must terminate/reap subprocesses on cancel_event and timeout."""
    import time

    from ggu_vdod.converter.handlers.base import run_cancellable_cli

    cancel_ev = threading.Event()
    registered = []
    unregistered = []

    def _trigger_cancel():
        time.sleep(0.25)
        cancel_ev.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="cancelled"):
        run_cancellable_cli(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cancel_event=cancel_ev,
            timeout=15.0,
            register_process=registered.append,
            unregister_process=unregistered.append,
        )
    elapsed = time.monotonic() - started
    assert elapsed < 4.0
    assert len(registered) == 1 and len(unregistered) == 1
    assert registered[0].poll() is not None

    with pytest.raises(RuntimeError, match="timed out"):
        run_cancellable_cli(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=1.0,
            error_prefix="Slow tool failed",
        )


def test_auth_dialogs_qss_disabled_and_worker_shutdown(qt_app):
    """UpgradeOrSignInDialog must not use invalid QSS opacity; AccountPopover/AuthGateWindow detach workers safely."""
    import time
    from PySide6.QtCore import QThread

    from ggu_vdod.auth.entitlements import GateDecision, GateReason
    from ggu_vdod.auth.service import AuthService
    from ggu_vdod.ui.qt.account_popover import AccountPopover, UpgradeOrSignInDialog
    from ggu_vdod.ui.qt.auth_gate_window import AuthGateWindow

    dlg = UpgradeOrSignInDialog(GateDecision(False, GateReason.PRO_REQUIRED, "pro", "Upgrade"))
    try:
        qss = dlg.primary_btn.styleSheet()
        assert "opacity:" not in qss
        assert "QPushButton#primary:disabled" in qss
    finally:
        dlg.close()
        dlg.deleteLater()

    class _SlowWorker(QThread):
        def run(self):
            time.sleep(0.15)

    svc = AuthService()
    pop = AccountPopover(svc)
    w1 = _SlowWorker(pop)
    pop._refresh_worker = w1
    w1.start()
    pop.shutdown()
    assert pop._refresh_worker is None
    pop.deleteLater()

    gate = AuthGateWindow(svc)
    w2 = _SlowWorker(gate)
    gate._otp_send_worker = w2
    w2.start()
    gate.shutdown()
    assert gate._otp_send_worker is None
    gate.deleteLater()
    qt_app.processEvents()


def test_frozen_restart_strips_exe_argv0_and_downloader_toolbar_fits(qt_app):
    """Frozen force-restart must pass sys.argv[1:] and Downloader queue toolbar must not shrink at 1280x760."""
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    with patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(settings={"last_update_check": 9999999999}, persist_settings=False)
    try:
        win.show()
        win.resize(1280, 760)
        qt_app.processEvents()

        for btn in (win.queue_recovery_btn, win.queue_retry_btn, win.queue_clear_btn):
            assert btn.width() >= btn.minimumSizeHint().width(), (
                f"{btn.text()!r} shrunk: width={btn.width()} < minSH={btn.minimumSizeHint().width()}"
            )

        captured: list[tuple[str, list[str]]] = []

        def _fake_start_detached(prog, args):
            captured.append((prog, list(args)))
            return True

        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "argv", ["GGU_VDOD.exe", "--private"]),
            patch("PySide6.QtCore.QProcess.startDetached", side_effect=_fake_start_detached),
            patch("PySide6.QtWidgets.QApplication.quit", lambda: None),
        ):
            win._on_restart_cleanup_finished()

        assert captured == [(sys.executable, ["--private"])]
    finally:
        win.force_close()
        win.deleteLater()
        qt_app.processEvents()
