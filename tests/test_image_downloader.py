"""Tests for the Raw & High-Resolution Image Downloader backend and Images UI workspace."""

from __future__ import annotations

import asyncio
from fractions import Fraction
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from PIL import Image
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QSystemTrayIcon


def _make_png_bytes(width: int = 32, height: int = 32, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_jpeg_with_exif(width: int = 48, height: int = 32) -> bytes:
    """Create a synthetic JPEG carrying EXIF + GPS IFD metadata."""
    img = Image.new("RGB", (width, height), (180, 90, 45))
    exif = Image.Exif()
    exif[0x010F] = "Canon"  # Make
    exif[0x0110] = "EOS R5"  # Model
    exif[0x0131] = "GGU Test Camera 1.0"  # Software
    gps_ifd = exif.get_ifd(0x8825)
    gps_ifd[1] = "N"
    gps_ifd[2] = (Fraction(37, 1), Fraction(46, 1), Fraction(30, 1))
    gps_ifd[3] = "W"
    gps_ifd[4] = (Fraction(122, 1), Fraction(25, 1), Fraction(10, 1))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes(), quality=95)
    return buf.getvalue()


def _snapshot_tree(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [p for p in sorted(root.rglob("*")) if p.is_file()]


@pytest.fixture
def isolated_cache_env(tmp_path, monkeypatch):
    """Isolate config dir, app cache dir, and CachePolicyManager singleton per test."""
    from ggu_vdod.config import manager, paths, store
    from ggu_vdod.core.cache_policy import reset_cache_policy_for_tests
    from ggu_vdod.services.crash import clear_in_memory_crash_reports
    from ggu_vdod.services.i18n import i18n

    app_data_root = tmp_path / "localappdata"
    app_data_root.mkdir(parents=True, exist_ok=True)
    cfg_dir = app_data_root / "GGU_VDOD"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    app_cache_dir = cfg_dir / "cache"
    cfg_file = cfg_dir / "config.json"
    hist_file = cfg_dir / "history.json"

    prev_profile = paths.get_active_profile() if hasattr(paths, "get_active_profile") else ""
    prev_config_dir = getattr(paths, "_ACTIVE_CONFIG_DIR", None)
    prev_lang = i18n.get_active_language()

    monkeypatch.setenv("LOCALAPPDATA", str(app_data_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(app_data_root))
    monkeypatch.setenv("GGU_VDOD_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(store, "CONFIG_FILE", str(cfg_file))
    monkeypatch.setattr(store, "HISTORY_FILE", str(hist_file))
    monkeypatch.setattr(manager, "load_config", store.load_config)
    monkeypatch.setattr(manager, "save_config", store.save_config)
    if hasattr(paths, "set_active_config_dir"):
        paths.set_active_config_dir(str(cfg_dir))

    isolated_mgr = manager.SettingsManager()
    monkeypatch.setattr(manager, "settings_manager", isolated_mgr)
    monkeypatch.setattr("ggu_vdod.ui.qt.main_window.settings_manager", isolated_mgr)
    i18n.set_language("en", save_pref=False)
    clear_in_memory_crash_reports()

    policy = reset_cache_policy_for_tests(app_cache_dir=app_cache_dir)
    try:
        yield {
            "tmp_path": tmp_path,
            "cfg_dir": cfg_dir,
            "app_cache_dir": app_cache_dir,
            "downloads_dir": tmp_path / "Downloads",
            "policy": policy,
            "settings_manager": isolated_mgr,
        }
    finally:
        reset_cache_policy_for_tests(app_cache_dir=None)
        clear_in_memory_crash_reports()
        i18n.set_language(prev_lang, save_pref=False)
        if hasattr(paths, "set_active_config_dir"):
            paths.set_active_config_dir(prev_config_dir)
        if hasattr(paths, "set_active_profile"):
            paths.set_active_profile(prev_profile or None)


@pytest.fixture
def qt_app():
    from ggu_vdod.ui.qt.application import create_qt_application
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app = create_qt_application([])
    yield app
    apply_theme(app, THEME_PRESETS["Dark"])


def _make_window(qt_app):
    from ggu_vdod.ui.qt.main_window import QtMainWindow

    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False), \
            patch.object(QtMainWindow, "_run_scheduled_update_check", lambda _self: None):
        win = QtMainWindow(
            settings={"last_update_check": int(time.time())},
            persist_settings=False,
        )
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
    for thread in threading.enumerate():
        if thread.name == "ggu-close-cleanup" and thread.is_alive():
            thread.join(timeout=2.0)


def _start_local_media_server(routes: dict[str, tuple[int, str, bytes]]):
    """Start a local ThreadingHTTPServer serving fixed routes {path: (status, ctype, body)}."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_HEAD(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path not in routes:
                self.send_response(404)
                self.end_headers()
                return
            status, ctype, body = routes[path]
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path not in routes:
                self.send_response(404)
                self.end_headers()
                return
            status, ctype, body = routes[path]
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            # Stream in small chunks so progress callbacks & .part files are observable
            chunk_size = max(64, len(body) // 4) if body else 64
            for offset in range(0, len(body), chunk_size):
                self.wfile.write(body[offset : offset + chunk_size])
                self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


# ---------------------------------------------------------------------------
# 1. cdn_unresizer tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source_url", "expected_url"),
    [
        # Twitter / X (?name=orig and :large -> ?name=orig)
        (
            "https://pbs.twimg.com/media/F9sampleExample?format=jpg&name=small",
            "https://pbs.twimg.com/media/F9sampleExample?format=jpg&name=orig",
        ),
        (
            "https://pbs.twimg.com/media/F9sampleExample.jpg:large",
            "https://pbs.twimg.com/media/F9sampleExample.jpg?name=orig",
        ),
        # WordPress -WxH. + resize query params
        (
            "https://blog.example.org/wp-content/uploads/2026/01/photo-1024x768.jpg?w=1024&resize=1024%2C768",
            "https://blog.example.org/wp-content/uploads/2026/01/photo.jpg",
        ),
        # Shopify size suffix + width query
        (
            "https://cdn.shopify.com/s/files/1/0001/product_800x800.jpg?width=800",
            "https://cdn.shopify.com/s/files/1/0001/product.jpg",
        ),
        # Imgur size suffix + _d.webp
        (
            "https://i.imgur.com/AbCdE12m.jpg",
            "https://i.imgur.com/AbCdE12.jpg",
        ),
        (
            "https://i.imgur.com/AbCdE12_d.webp?maxwidth=760&fidelity=grand",
            "https://i.imgur.com/AbCdE12.jpg",
        ),
        # Wikimedia Commons /thumb/
        (
            "https://upload.wikimedia.org/wikipedia/commons/thumb/4/47/PNG_transparency_demonstration_1.png/800px-PNG_transparency_demonstration_1.png",
            "https://upload.wikimedia.org/wikipedia/commons/4/47/PNG_transparency_demonstration_1.png",
        ),
        # Google Photos / lh3 =s0
        (
            "https://lh3.googleusercontent.com/pw/ABC123=w400-h300-no",
            "https://lh3.googleusercontent.com/pw/ABC123=s0",
        ),
        (
            "https://lh3.googleusercontent.com/xyz/w640-h480/photo.jpg",
            "https://lh3.googleusercontent.com/xyz/s0/photo.jpg",
        ),
        # Reddit preview.redd.it -> i.redd.it and strip resize params
        (
            "https://preview.redd.it/abc123def.png?width=640&format=png&auto=webp&s=deadbeef",
            "https://i.redd.it/abc123def.png",
        ),
        (
            "https://i.redd.it/abc123def.jpg?width=1080&auto=webp",
            "https://i.redd.it/abc123def.jpg",
        ),
        # Unknown URL unchanged
        (
            "https://static.example.net/gallery/master/shot_01.dng",
            "https://static.example.net/gallery/master/shot_01.dng",
        ),
    ],
)
def test_cdn_unresizer_url_upgrades(source_url, expected_url):
    from ggu_vdod.image_downloader.cdn_unresizer import upgrade_cdn_url

    assert upgrade_cdn_url(source_url) == expected_url


def test_cdn_unresizer_mocked_head_and_range_fallback():
    from ggu_vdod.image_downloader import cdn_unresizer

    class _FakeHeaders(dict):
        def get(self, key, default=None):
            for k, v in self.items():
                if k.lower() == str(key).lower():
                    return v
            return default

    class _FakeResponse:
        def __init__(self, status: int, headers: dict[str, str], final_url: str):
            self.status = status
            self.headers = _FakeHeaders(headers)
            self._final_url = final_url

        def geturl(self) -> str:
            return self._final_url

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    seen_methods: list[str] = []

    def _fake_urlopen(req, timeout=10.0, context=None):  # noqa: ARG001
        method = req.get_method()
        seen_methods.append(method)
        if method == "HEAD":
            raise urllib.error.HTTPError(
                req.full_url,
                405,
                "Method Not Allowed",
                _FakeHeaders({"Content-Type": "text/plain"}),
                None,
            )
        return _FakeResponse(
            206,
            {"Content-Type": "image/png", "Content-Range": "bytes 0-0/8192"},
            req.full_url,
        )

    with patch.object(cdn_unresizer, "_has_module", return_value=False), \
            patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        res = cdn_unresizer.verify_url_head("https://example.com/photo.png")
        assert seen_methods == ["HEAD", "GET"]
        assert res.ok is True
        assert res.status_code == 206
        assert res.content_length == 8192
        assert res.inferred_ext == "png"
        assert res.is_image is True

        async_res = asyncio.run(cdn_unresizer.async_verify_url_head("https://example.com/photo.png"))
        assert async_res.ok is True
        assert async_res.content_length == 8192

    # resolve_best_image_url falls back to original URL when upgraded URL returns 404
    orig = "https://pbs.twimg.com/media/F9abc?format=jpg&name=small"
    upgraded = "https://pbs.twimg.com/media/F9abc?format=jpg&name=orig"

    def _fake_head(cand, **_kwargs):
        if cand == upgraded:
            return cdn_unresizer.HeadCheckResult(url=cand, ok=False, status_code=404)
        return cdn_unresizer.HeadCheckResult(
            url=cand,
            ok=True,
            status_code=200,
            content_type="image/jpeg",
            content_length=204800,
            final_url=cand,
        )

    with patch.object(cdn_unresizer, "verify_url_head", side_effect=_fake_head):
        best_url, head_res = cdn_unresizer.resolve_best_image_url(orig, verify_head=True)
        assert best_url == orig
        assert head_res is not None and head_res.ok is True
        assert head_res.content_length == 204800


# ---------------------------------------------------------------------------
# 2. extractors tests (3-tier pipeline)
# ---------------------------------------------------------------------------


def test_extractors_detect_image_engines():
    from ggu_vdod.image_downloader import detect_image_engines

    engines = detect_image_engines()
    assert set(engines.keys()) == {"gallery_dl", "httpx", "curl_cffi", "yt_dlp", "pillow"}
    assert all(isinstance(v, bool) for v in engines.values())
    assert engines["pillow"] is True
    assert engines["curl_cffi"] is True
    assert engines["yt_dlp"] is True


def test_extractors_tier1_mocked_gallery_dl(isolated_cache_env):
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.image_downloader import extractors

    policy = isolated_cache_env["policy"]
    app_cache_dir = isolated_cache_env["app_cache_dir"]
    policy.set_mode(CacheMode.PRIVATE)

    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []

    gdl_payload = json.dumps(
        [
            [
                3,
                "https://cdn.example.com/albums/art_master.png",
                {
                    "width": 3840,
                    "height": 2160,
                    "title": "Art Master",
                    "gallery_title": "Portfolio 2026",
                    "extension": "png",
                    "filesize": 1234567,
                },
            ]
        ]
    )

    class _FakeProc:
        returncode = 0

        def poll(self):
            return 0

        def communicate(self, timeout=None):  # noqa: ARG002
            return gdl_payload, ""

    def _fake_popen(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        captured_envs.append(dict(kwargs.get("env") or {}))
        return _FakeProc()

    with patch.object(extractors.shutil, "which", return_value="gallery-dl"), \
            patch.object(extractors.subprocess, "Popen", side_effect=_fake_popen):
        assets = extractors.extract_images(
            ["https://example.com/user/gallery"],
            options={"engine": "gallery-dl"},
        )

    assert len(assets) == 1
    asset = assets[0]
    assert asset.url == "https://cdn.example.com/albums/art_master.png"
    assert asset.engine == "gallery-dl"
    assert asset.tier == 1
    assert asset.width == 3840
    assert asset.height == 2160
    assert asset.gallery_name == "Portfolio 2026"
    assert asset.ext == "png"

    assert captured_cmds
    assert "--dump-json" in captured_cmds[0]
    assert "cache.file=null" in captured_cmds[0]
    assert "--config-ignore" in captured_cmds[0]
    assert captured_envs[0].get("GALLERYDL_CACHE") == ""
    assert not _snapshot_tree(app_cache_dir)


def test_extractors_tier2_real_html_and_direct_dng():
    from ggu_vdod.image_downloader import extractors

    html_doc = """
    <!doctype html>
    <html>
      <head>
        <title>Studio RAW &amp; Photo Gallery</title>
        <meta property="og:image" content="https://pbs.twimg.com/media/OgHero?format=jpg&name=small" />
        <meta name="twitter:image" content="https://blog.example.org/wp-content/uploads/tw-640x480.jpg" />
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "ImageObject",
            "contentUrl": "https://cdn.example.org/ld/full_frame.tiff",
            "width": 4000,
            "height": 3000,
            "name": "JSON LD Full Frame"
          }
        </script>
      </head>
      <body>
        <picture>
          <source srcset="https://cdn.example.org/pic-400.webp 400w, https://cdn.example.org/pic-2400.webp 2400w" />
          <img src="/fallback_low.jpg" alt="Picture Element" />
        </picture>
        <img data-src="https://i.imgur.com/LazyI12m.jpg" width="1600" height="900" alt="Lazy Hero" />
        <img src="https://example.org/pixel.gif" width="1" height="1" />
        <img src="data:image/png;base64,iVBORw0KGgo=" />
        <a href="/raw/studio_master.dng" title="Camera RAW">Download DNG</a>
      </body>
    </html>
    """

    with patch.object(
        extractors,
        "_fetch_html_sync",
        return_value=("https://example.org/gallery/index.html", "text/html; charset=utf-8", html_doc),
    ):
        assets = extractors.extract_images(
            ["https://example.org/gallery/index.html"],
            options={"engine": "smart_scrape", "probe_head": False},
        )

    urls = {a.url for a in assets}
    assert "https://pbs.twimg.com/media/OgHero?format=jpg&name=orig" in urls
    assert "https://blog.example.org/wp-content/uploads/tw.jpg" in urls
    assert "https://cdn.example.org/ld/full_frame.tiff" in urls
    assert "https://cdn.example.org/pic-2400.webp" in urls
    assert "https://cdn.example.org/pic-400.webp" not in urls
    assert "https://i.imgur.com/LazyI12.jpg" in urls
    assert "https://example.org/raw/studio_master.dng" in urls
    assert not any("pixel.gif" in u or u.startswith("data:") for u in urls)

    dng_asset = next(a for a in assets if a.url.endswith("studio_master.dng"))
    assert dng_asset.ext == "dng"
    assert dng_asset.tier == 2
    assert dng_asset.gallery_name == "Studio RAW & Photo Gallery"

    # include_raw=False filters out .dng links
    no_raw_assets = extractors.parse_html_images(
        html_doc,
        "https://example.org/gallery/index.html",
        include_raw=False,
    )
    assert not any(a.ext == "dng" for a in no_raw_assets)

    # Direct .dng URL extraction without network I/O when probe_head=False
    direct_assets = extractors.extract_images(
        ["https://camera.example.org/shots/IMG_0042.dng"],
        options={"probe_head": False},
    )
    assert len(direct_assets) == 1
    assert direct_assets[0].ext == "dng"
    assert direct_assets[0].engine == "direct"
    assert direct_assets[0].tier == 2


def test_extractors_tier3_mocked_ytdlp_fallback(isolated_cache_env):
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.image_downloader import extractors

    policy = isolated_cache_env["policy"]
    policy.set_mode(CacheMode.PRIVATE)

    seen_ydl_opts: list[dict] = []
    extract_calls: list[tuple[str, bool]] = []

    class _FakeYDL:
        def __init__(self, opts):
            seen_ydl_opts.append(dict(opts))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, url, download=True):
            extract_calls.append((url, download))
            return {
                "title": "Demo Video Cover",
                "webpage_url": url,
                "thumbnails": [
                    {"url": "https://i.ytimg.com/vi/abc/sddefault.jpg", "width": 640, "height": 480},
                    {"url": "https://i.ytimg.com/vi/abc/maxresdefault.jpg", "width": 1280, "height": 720},
                ],
            }

    import yt_dlp

    with patch.object(yt_dlp, "YoutubeDL", _FakeYDL), \
            patch.object(extractors, "_extract_tier1_gallery_dl", return_value=[]), \
            patch.object(extractors, "_extract_tier2_smart_scrape", return_value=[]):
        assets = extractors.extract_images(["https://video.example.com/watch?v=abc"])

    assert len(assets) == 1
    assert assets[0].url == "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    assert assets[0].width == 1280
    assert assets[0].height == 720
    assert assets[0].engine == "yt-dlp"
    assert assets[0].tier == 3
    assert extract_calls == [("https://video.example.com/watch?v=abc", False)]
    assert seen_ydl_opts[0].get("skip_download") is True
    assert seen_ydl_opts[0].get("cachedir") is False


# ---------------------------------------------------------------------------
# 3. downloader tests (async streaming, .part, SHA-256 dedupe, filters, folders, Private Mode)
# ---------------------------------------------------------------------------


def test_downloader_streaming_part_rename_dedupe_min_res_and_folders(tmp_path):
    from ggu_vdod.image_downloader import ImageAsset, ImageDownloader

    png_1080 = _make_png_bytes(1920, 1080, (15, 110, 210))
    png_480 = _make_png_bytes(640, 480, (220, 50, 50))
    png_other = _make_png_bytes(1280, 1080, (40, 180, 90))

    routes = {
        "/img_1080_a.png": (200, "image/png", png_1080),
        "/img_1080_dup.png": (200, "image/png", png_1080),  # identical bytes -> dedupe skip
        "/img_480_small.png": (200, "image/png", png_480),  # below 1080p -> resolution skip
        "/img_1080_b.png": (200, "image/png", png_other),
    }
    server, thread = _start_local_media_server(routes)
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        out_flat = tmp_path / "flat_out"
        part_seen_during_progress: list[str] = []

        def _on_progress(_asset, _done, _total):
            for p in out_flat.glob("*.part"):
                part_seen_during_progress.append(p.name)

        assets = [
            ImageAsset(
                url=f"{base_url}/img_1080_a.png",
                filename="alpha.png",
                gallery_name="Album Alpha",
                domain="alpha.example.com",
            ),
            ImageAsset(
                url=f"{base_url}/img_1080_dup.png",
                filename="alpha_copy.png",
                gallery_name="Album Alpha",
                domain="alpha.example.com",
            ),
            ImageAsset(
                url=f"{base_url}/img_480_small.png",
                filename="small.png",
                gallery_name="Album Alpha",
                domain="alpha.example.com",
            ),
            ImageAsset(
                url=f"{base_url}/img_1080_b.png",
                filename="beta.png",
                gallery_name="Album Beta",
                domain="beta.example.com",
            ),
        ]

        # Run dedupe + min_resolution with parallel_streams=1 so duplicate check is deterministic
        dl = ImageDownloader(
            {
                "output_dir": str(out_flat),
                "min_resolution": "1080p",
                "folder_structure": "flat",
                "parallel_streams": 1,
                "dedupe_sha256": True,
            },
            on_progress=_on_progress,
        )
        results = asyncio.run(dl.download_all(assets))
        assert len(results) == 4

        by_name = {r.asset.filename: r for r in results}
        assert by_name["alpha.png"].status == "completed"
        assert Path(by_name["alpha.png"].output_path).is_file()
        assert by_name["alpha_copy.png"].status == "skipped"
        assert by_name["alpha_copy.png"].skipped_reason == "duplicate_sha256"
        assert by_name["small.png"].status == "skipped"
        assert by_name["small.png"].skipped_reason == "below_min_resolution"
        assert by_name["beta.png"].status == "completed"
        assert Path(by_name["beta.png"].output_path).is_file()

        assert part_seen_during_progress, "Expected atomic .part temp file during streaming"
        assert not list(out_flat.glob("*.part")), "No .part files should remain after completion"
        assert {p.name for p in out_flat.iterdir()} == {"alpha.png", "beta.png"}

        # Test concurrent multi-stream download with folder_structure="gallery"
        out_gallery = tmp_path / "gallery_out"
        dl_gallery = ImageDownloader(
            {
                "output_dir": str(out_gallery),
                "folder_structure": "gallery",
                "parallel_streams": 3,
                "dedupe_sha256": False,
            }
        )
        res_gallery = asyncio.run(dl_gallery.download_all([assets[0], assets[3]]))
        assert all(r.status == "completed" for r in res_gallery)
        assert (out_gallery / "Album Alpha" / "alpha.png").is_file()
        assert (out_gallery / "Album Beta" / "beta.png").is_file()

        # Test folder_structure="domain"
        out_domain = tmp_path / "domain_out"
        dl_domain = ImageDownloader(
            {
                "output_dir": str(out_domain),
                "folder_structure": "domain",
                "parallel_streams": 2,
                "dedupe_sha256": False,
            }
        )
        res_domain = asyncio.run(dl_domain.download_all([assets[0], assets[3]]))
        assert all(r.status == "completed" for r in res_domain)
        assert (out_domain / "alpha.example.com" / "alpha.png").is_file()
        assert (out_domain / "beta.example.com" / "beta.png").is_file()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_downloader_private_mode_zero_trace(isolated_cache_env):
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.image_downloader import (
        ImageAsset,
        ImageDownloader,
        clear_private_session_state,
        extract_images,
    )

    policy = isolated_cache_env["policy"]
    app_cache_dir = isolated_cache_env["app_cache_dir"]
    downloads_dir = isolated_cache_env["downloads_dir"]
    downloads_dir.mkdir(parents=True, exist_ok=True)

    jpg_bytes = _make_jpeg_with_exif(320, 240)
    html_bytes = (
        '<html><body><img src="/gallery/private_shot.jpg" width="320" height="240"></body></html>'
    ).encode("utf-8")

    routes = {
        "/gallery/": (200, "text/html; charset=utf-8", html_bytes),
        "/gallery/private_shot.jpg": (200, "image/jpeg", jpg_bytes),
    }
    server, thread = _start_local_media_server(routes)
    base_url = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        policy.set_mode(CacheMode.PRIVATE)
        assert policy.is_private() is True

        assets = extract_images(
            [f"{base_url}/gallery/"],
            options={"engine": "smart_scrape", "probe_head": True},
        )
        assert len(assets) == 1

        dl = ImageDownloader(
            {
                "output_dir": str(downloads_dir),
                "save_as": "webp",
                "strip_exif": True,
            }
        )
        preview = dl.fetch_thumbnail_sync(f"{base_url}/gallery/private_shot.jpg")
        assert preview == jpg_bytes
        assert isinstance(policy.get_cached_metadata(f"img_thumb:{base_url}/gallery/private_shot.jpg"), bytes)

        results = dl.download_all_sync(assets)
        assert len(results) == 1
        assert results[0].status == "completed"
        final_file = Path(results[0].output_path)
        assert final_file.is_file() and final_file.suffix == ".webp"

        # Zero files written under <app_cache>
        assert _snapshot_tree(app_cache_dir) == []

        # Clearing private session state wipes RAM preview cache but keeps user output file
        clear_private_session_state()
        assert policy.get_cached_metadata(f"img_thumb:{base_url}/gallery/private_shot.jpg") is None
        assert final_file.is_file()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 4. postprocess tests (EXIF/GPS strip + ImageHandler conversion)
# ---------------------------------------------------------------------------


def test_postprocess_strips_exif_gps_and_converts_via_image_handler(isolated_cache_env, tmp_path):
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.image_downloader.postprocess import postprocess_image, strip_svg_metadata

    policy = isolated_cache_env["policy"]
    app_cache_dir = isolated_cache_env["app_cache_dir"]
    policy.set_mode(CacheMode.PRIVATE)

    src_jpg = tmp_path / "with_gps.jpg"
    src_jpg.write_bytes(_make_jpeg_with_exif(64, 40))

    with Image.open(src_jpg) as orig_img:
        orig_exif = orig_img.getexif()
        assert orig_exif.get(0x010F) == "Canon"
        assert orig_exif.get_ifd(0x8825), "Expected GPSInfo IFD in synthetic source JPEG"

    # Strip EXIF/GPS in original JPEG format
    stripped_jpg = tmp_path / "stripped.jpg"
    out_jpg = postprocess_image(src_jpg, stripped_jpg, target_format="original", strip_exif=True)
    assert out_jpg == stripped_jpg
    assert stripped_jpg.is_file()
    with Image.open(stripped_jpg) as clean_img:
        assert clean_img.format == "JPEG"
        assert clean_img.size == (64, 40)
        assert len(clean_img.getexif()) == 0
        assert clean_img.getexif().get_ifd(0x8825) == {}
        assert "exif" not in clean_img.info

    # Convert format via ImageHandler (JPEG -> WEBP) + strip EXIF
    converted_webp = tmp_path / "converted.webp"
    out_webp = postprocess_image(src_jpg, converted_webp, target_format="webp", strip_exif=True, quality=90)
    assert out_webp == converted_webp
    assert converted_webp.is_file()
    with Image.open(converted_webp) as webp_img:
        assert webp_img.format == "WEBP"
        assert webp_img.size == (64, 40)
        assert len(webp_img.getexif()) == 0

    # Strip SVG comments and <metadata>
    src_svg = tmp_path / "vector.svg"
    src_svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><!-- secret comment --><metadata><rdf:RDF/></metadata><rect width="10" height="10"/></svg>',
        encoding="utf-8",
    )
    cleaned_svg = strip_svg_metadata(src_svg, tmp_path / "vector_clean.svg")
    svg_text = cleaned_svg.read_text(encoding="utf-8")
    assert "secret comment" not in svg_text
    assert "<metadata" not in svg_text
    assert "<rect" in svg_text

    # Private Mode temp staging left 0 files in <app_cache>
    assert _snapshot_tree(app_cache_dir) == []


# ---------------------------------------------------------------------------
# 5. UI Smoke Tests (ImagesWorkspaceWidget + QtMainWindow in Dark & White)
# ---------------------------------------------------------------------------


def _pump_until(qt_app, predicate, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return
        time.sleep(0.02)
    qt_app.processEvents()
    assert predicate(), "Timed out waiting for Qt UI condition"


@pytest.mark.parametrize("theme_name", ["Dark", "White"])
def test_images_ui_smoke_dark_and_white(qt_app, isolated_cache_env, tmp_path, theme_name):
    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.image_downloader.models import ImageAsset
    from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme

    app_cache_dir = isolated_cache_env["app_cache_dir"]
    policy = isolated_cache_env["policy"]
    save_dir = tmp_path / "user_images_save"
    save_dir.mkdir(parents=True, exist_ok=True)

    win = _make_window(qt_app)
    try:
        win._on_title_theme_selected(theme_name)
        win.resize(1360, 860)
        win.show()
        qt_app.processEvents()

        # 1. Sidebar order: Downloader -> Images -> Sessions, index 4
        rail = win.nav_rail
        rail_layout = rail.layout()
        assert rail_layout.indexOf(rail.downloader_btn) < rail_layout.indexOf(rail.images_btn)
        assert rail_layout.indexOf(rail.images_btn) < rail_layout.indexOf(rail.sessions_btn)
        assert not hasattr(rail, "image_engine_label")
        assert not hasattr(rail, "ffmpeg_dot")

        rail.images_btn.click()
        qt_app.processEvents()
        assert win.page_stack.currentIndex() == 4
        assert win.page_stack.currentWidget() is win.images_widget

        iw = win.images_widget
        iw.output_dir_edit.setText(str(save_dir))

        # 2. Zero Load Sample / Scan Media buttons; entering URL triggers debounced auto-scan
        assert not hasattr(iw, "load_sample_btn")
        assert not hasattr(iw, "scan_btn")
        iw.url_input.setPlainText("https://upload.wikimedia.org/wiki/File:Example.jpg\nhttps://pbs.twimg.com/media/sample.jpg")
        qt_app.processEvents()
        assert "upload.wikimedia.org" in iw.url_input.toPlainText()
        assert "pbs.twimg.com" in iw.url_input.toPlainText()

        # 3. Scan Media (mock extract_images + fetch_thumbnail_sync for deterministic offline smoke test)
        png_bytes = _make_png_bytes(48, 36, (30, 140, 220))
        long_filename = (
            "very_long_camera_raw_burst_sequence_dsc09999_full_resolution_edited_"
            "master_archival_studio_color_graded_hdr_panorama_capture_v2_final_001.dng"
        )
        sample_assets = [
            ImageAsset(
                url="https://example.com/a/hero.png",
                filename="hero_image.png",
                ext="png",
                width=1920,
                height=1080,
                size_bytes=512000,
                domain="example.com",
                engine="smart-scrape",
                tier=2,
            ),
            ImageAsset(
                url=f"https://example.com/raw/{long_filename}",
                filename=long_filename,
                ext="dng",
                width=6000,
                height=4000,
                size_bytes=2048000,
                domain="example.com",
                engine="smart-scrape",
                tier=2,
            ),
        ]

        from ggu_vdod import image_downloader as img_pkg
        from ggu_vdod.image_downloader import downloader as img_dl_mod

        with patch.object(img_pkg, "extract_images", return_value=sample_assets), \
                patch.object(img_dl_mod.ImageDownloader, "fetch_thumbnail_sync", return_value=png_bytes):
            iw.scan_media()
            _pump_until(
                qt_app,
                lambda: len(iw._asset_cards) == 2,
                timeout=5.0,
            )
            _pump_until(
                qt_app,
                lambda: len(iw._ram_thumbnails) >= 1,
                timeout=3.0,
            )

        assert rail.images_badge.text() == "2"
        assert "2 / 2" in iw.selection_summary_lbl.text()

        # 4. Select None / Select All
        iw.select_none_btn.click()
        qt_app.processEvents()
        assert "0 / 2" in iw.selection_summary_lbl.text()
        assert iw.download_btn.isEnabled() is False

        iw.select_all_btn.click()
        qt_app.processEvents()
        assert "2 / 2" in iw.selection_summary_lbl.text()
        assert iw.download_btn.isEnabled() is True

        # 5. Middle-elided queue filenames
        row_idx = iw._upsert_queue_row(sample_assets[1])
        iw._re_elide_queue_filenames()
        qt_app.processEvents()
        file_item = iw.queue_table.item(row_idx, 1)
        assert file_item is not None
        elided_text = file_item.text()
        assert len(elided_text) < len(long_filename)
        assert ("…" in elided_text) or ("..." in elided_text)
        assert long_filename in str(file_item.data(Qt.ItemDataRole.ToolTipRole) or "")
        assert file_item.data(Qt.ItemDataRole.UserRole) == long_filename

        # 6. Private Mode toggle clears ephemeral previews & private cards without touching Save To files
        user_file = save_dir / "kept_user_deliverable.dng"
        user_file.write_bytes(b"RAW-USER-DELIVERABLE")
        iw.clear_queue()
        iw._clear_discovered_assets()
        qt_app.processEvents()

        # Clear any cache created during Normal Mode before entering Private Mode
        for p in _snapshot_tree(app_cache_dir):
            p.unlink(missing_ok=True)

        policy.set_mode(CacheMode.PRIVATE)
        qt_app.processEvents()
        assert iw._private_mode_active is True

        with patch.object(img_pkg, "extract_images", return_value=[sample_assets[0]]), \
                patch.object(img_dl_mod.ImageDownloader, "fetch_thumbnail_sync", return_value=png_bytes):
            iw.scan_media()
            _pump_until(
                qt_app,
                lambda: len(iw._asset_cards) == 1,
                timeout=5.0,
            )
            _pump_until(
                qt_app,
                lambda: len(iw._ram_thumbnails) >= 1,
                timeout=3.0,
            )
        iw._upsert_queue_row(sample_assets[0])
        iw._private_job_keys.add(sample_assets[0].asset_id)
        qt_app.processEvents()
        assert _snapshot_tree(app_cache_dir) == []

        # Exit Private Mode -> Normal Mode: ephemeral previews/cards cleared, user Save To file intact
        policy.set_mode(CacheMode.NORMAL)
        qt_app.processEvents()
        assert iw._private_mode_active is False
        assert len(iw._asset_cards) == 0
        assert len(iw._ram_thumbnails) == 0
        assert iw.queue_table.rowCount() == 0
        assert user_file.is_file()
        assert user_file.read_bytes() == b"RAW-USER-DELIVERABLE"
    finally:
        _cleanup_window(win, qt_app)



# ---------------------------------------------------------------------------
# 6. Part 2 Refinements Tests (aliases, reserved names, ICC, CSS bg, filter, gallery-dl row)
# ---------------------------------------------------------------------------


def test_models_windows_reserved_names_and_part2_aliases():
    from ggu_vdod.image_downloader.models import (
        ImageAsset,
        ImageDownloadOptions,
        coerce_options,
        parse_min_resolution,
        sanitize_filename,
    )

    # Windows reserved device names must be prefixed safely
    for reserved in ("CON", "con.png", "PRN.jpg", "AUX", "NUL.dng", "COM1.webp", "lpt9.tiff"):
        cleaned = sanitize_filename(reserved)
        assert cleaned.startswith("_"), f"Expected reserved name {reserved!r} to be prefixed, got {cleaned!r}"
        assert cleaned.upper().lstrip("_").startswith(reserved.partition(".")[0].upper())

    # ImageAsset Part 2 compatibility properties
    asset = ImageAsset(
        url="https://cdn.example.org/photos/full.png",
        thumbnail_url="https://cdn.example.org/photos/thumb.png",
        domain="cdn.example.org",
        engine="smart-scrape",
        tier=2,
        width=2400,
        height=1600,
        ext="png",
        metadata={"camera": "Sony", "model": "A7RV", "color_space": "sRGB"},
    )
    assert asset.id == asset.asset_id
    assert asset.preview_url == "https://cdn.example.org/photos/thumb.png"
    assert asset.source_tier == "Tier 2 (smart-scrape)"
    assert asset.site_name == "cdn.example.org"
    assert "Sony" in asset.exif_summary and "A7RV" in asset.exif_summary

    asset.id = "custom123"
    asset.preview_url = "https://cdn.example.org/photos/thumb2.png"
    asset.source_tier = "Tier 1 (gallery-dl)"
    asset.site_name = "Example Gallery"
    assert asset.asset_id == "custom123"
    assert asset.thumbnail_url == "https://cdn.example.org/photos/thumb2.png"
    assert asset.source_tier == "Tier 1 (gallery-dl)"
    assert asset.site_name == "Example Gallery"

    # ImageDownloadOptions aliases + coerce_options + >= 800px parsing
    opts = coerce_options(
        {
            "folder_mode": "gallery",
            "concurrency": 6,
            "deduplicate_sha256": False,
            "extractor_mode": "smart_scrape",
            "min_resolution": ">= 800px",
        }
    )
    assert isinstance(opts, ImageDownloadOptions)
    assert opts.folder_structure == "gallery"
    assert opts.folder_mode == "gallery"
    assert opts.parallel_streams == 6
    assert opts.concurrency == 6
    assert opts.dedupe_sha256 is False
    assert opts.deduplicate_sha256 is False
    assert opts.engine == "smart_scrape"
    assert opts.extractor_mode == "smart_scrape"
    assert parse_min_resolution(opts.min_resolution) == 800


def test_part2_icc_profile_css_bg_and_existing_output_dir_dedupe(isolated_cache_env, tmp_path):
    from PIL import ImageCms

    from ggu_vdod.core.cache_policy import CacheMode
    from ggu_vdod.image_downloader import ImageAsset, ImageDownloader, extractors, postprocess_image

    # 1. CSS background-image: url(...) extraction + preload link + tiny sprite skip
    html_doc = """
    <html>
      <head>
        <link rel="preload" as="image" href="https://cdn.example.org/preload_banner.jpg" />
      </head>
      <body>
        <div class="hero" style="background-image: url('https://cdn.example.org/hero_bg.webp');" width="1920" height="1080"></div>
        <img src="https://cdn.example.org/ui/icon_sprite.png" width="24" height="24" />
      </body>
    </html>
    """
    assets = extractors.parse_html_images(html_doc, "https://example.org/gallery")
    urls = {a.url for a in assets}
    assert "https://cdn.example.org/preload_banner.jpg" in urls
    assert "https://cdn.example.org/hero_bg.webp" in urls

    # 2. icc_profile preservation when strip_exif=True
    srgb_icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    img = Image.new("RGB", (64, 48), (60, 130, 190))
    exif = Image.Exif()
    exif[0x010F] = "Nikon"
    exif[0x0110] = "Z8"
    gps_ifd = exif.get_ifd(0x8825)
    gps_ifd[1] = "N"
    gps_ifd[2] = (Fraction(35, 1), Fraction(40, 1), Fraction(10, 1))
    src_jpg = tmp_path / "with_icc_and_exif.jpg"
    img.save(src_jpg, format="JPEG", exif=exif.tobytes(), icc_profile=srgb_icc, quality=95)

    stripped_jpg = tmp_path / "stripped_with_icc.jpg"
    postprocess_image(src_jpg, stripped_jpg, target_format="original", strip_exif=True)
    with Image.open(stripped_jpg) as clean_img:
        assert len(clean_img.getexif()) == 0
        assert clean_img.getexif().get_ifd(0x8825) == {}
        assert clean_img.info.get("icc_profile") == srgb_icc

    # 3. Normal Mode existing-file SHA-256 skip in output_dir
    policy = isolated_cache_env["policy"]
    policy.set_mode(CacheMode.NORMAL)
    out_dir = tmp_path / "normal_dedupe_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    png_bytes = _make_png_bytes(120, 90, (90, 60, 200))
    existing_file = out_dir / "already_saved.png"
    existing_file.write_bytes(png_bytes)

    server, thread = _start_local_media_server({"/fresh_name.png": (200, "image/png", png_bytes)})
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        dl = ImageDownloader({"output_dir": str(out_dir), "dedupe_sha256": True})
        res = dl.download_all_sync([ImageAsset(url=f"{base_url}/fresh_name.png", filename="fresh_name.png")])
        assert len(res) == 1
        assert res[0].status == "skipped"
        assert res[0].skipped_reason == "duplicate_sha256"
        assert Path(res[0].output_path) == existing_file
        assert not (out_dir / "fresh_name.png").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_part2_ui_min_res_contact_sheet_filter_and_gallery_dl_toolchain_row(qt_app, isolated_cache_env, tmp_path):
    from ggu_vdod.image_downloader import downloader as img_dl_mod
    from ggu_vdod.image_downloader.models import ImageAsset
    from ggu_vdod.ui.qt.dialogs import OptionalToolchainsWidget

    win = _make_window(qt_app)
    try:
        win.resize(1360, 860)
        win.show()
        win.nav_rail.images_btn.click()
        qt_app.processEvents()

        iw = win.images_widget
        assets = [
            ImageAsset(url="https://example.com/a_500.png", filename="a_500.png", width=500, height=400, size_bytes=100_000),
            ImageAsset(url="https://example.com/b_1200.png", filename="b_1200.png", width=1200, height=900, size_bytes=200_000),
            ImageAsset(url="https://example.com/c_2400.png", filename="c_2400.png", width=2400, height=1600, size_bytes=300_000),
            ImageAsset(url="https://example.com/d_4k.png", filename="d_4k.png", width=3840, height=2160, size_bytes=400_000),
        ]
        png_bytes = _make_png_bytes(16, 16)
        with patch.object(img_dl_mod.ImageDownloader, "fetch_thumbnail_sync", return_value=png_bytes):
            iw.set_discovered_assets(assets, tier_label="Tier 2 · Smart Scrape")
            _pump_until(qt_app, lambda: iw._thumb_pool.activeThreadCount() == 0, timeout=3.0)
        qt_app.processEvents()
        assert len(iw._visible_assets()) == 4
        assert win.nav_rail.images_badge.text() == "4"
        assert "4 / 4" in iw.selection_summary_lbl.text()

        # Instant in-memory filter: >= 800px -> 3 assets
        idx_800 = iw.min_res_combo.findData("800")
        assert idx_800 >= 0
        iw.min_res_combo.setCurrentIndex(idx_800)
        qt_app.processEvents()
        assert [a.filename for a in iw._visible_assets()] == ["b_1200.png", "c_2400.png", "d_4k.png"]
        assert win.nav_rail.images_badge.text() == "3"
        assert "3 / 3" in iw.selection_summary_lbl.text()

        # >= 1920px -> 2 assets
        idx_1920 = iw.min_res_combo.findData("1920")
        assert idx_1920 >= 0
        iw.min_res_combo.setCurrentIndex(idx_1920)
        qt_app.processEvents()
        assert [a.filename for a in iw._visible_assets()] == ["c_2400.png", "d_4k.png"]
        assert win.nav_rail.images_badge.text() == "2"

        # >= 3840px -> 1 asset
        idx_3840 = iw.min_res_combo.findData("3840")
        assert idx_3840 >= 0
        iw.min_res_combo.setCurrentIndex(idx_3840)
        qt_app.processEvents()
        assert [a.filename for a in iw._visible_assets()] == ["d_4k.png"]
        assert win.nav_rail.images_badge.text() == "1"

        # Back to All -> 4 assets
        idx_any = iw.min_res_combo.findData("any")
        iw.min_res_combo.setCurrentIndex(idx_any)
        qt_app.processEvents()
        assert len(iw._visible_assets()) == 4

        # OptionalToolchainsWidget includes gallery-dl row
        toolchains_w = OptionalToolchainsWidget()
        try:
            _pump_until(qt_app, lambda: toolchains_w._pool.activeThreadCount() == 0, timeout=4.0)
            qt_app.processEvents()
            assert "gallery-dl" in toolchains_w._row_by_key
            gdl_row = toolchains_w._row_by_key["gallery-dl"]
            assert toolchains_w.table.item(gdl_row, 0).text() == "gallery-dl"
        finally:
            toolchains_w._pool.waitForDone(1500)
            toolchains_w.deleteLater()
    finally:
        _cleanup_window(win, qt_app)
