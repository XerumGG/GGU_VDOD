"""Regression coverage: GitHub rate-limit classification, generic 403, updater security, and UpdateBanner."""

import hashlib
import os
import socket
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.services.errors import classify_error  # noqa: E402
from ggu_vdod.services import updates  # noqa: E402


def _make_pe_bytes(total_size=6 * 1024 * 1024, e_lfanew=0x80, pe_sig=b"PE\x00\x00"):
    buf = bytearray(total_size)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    if pe_sig and 0 <= e_lfanew <= total_size - len(pe_sig):
        buf[e_lfanew:e_lfanew + len(pe_sig)] = pe_sig
    return bytes(buf)


class ForbiddenClassificationTests(unittest.TestCase):
    def test_github_rate_limit_is_not_reported_as_http_429(self):
        details = classify_error(
            "Could not reach GitHub Releases: HTTP Error 403: rate limit exceeded",
            context="update check",
        )
        self.assertEqual(details.code, "ERR_GITHUB_RATE_LIMIT")
        self.assertIn("not a problem with your PC", details.simple_message)
        self.assertIn("Releases page", details.recommendation)

    def test_plain_403_forbidden_gets_friendly_auth_guidance(self):
        details = classify_error("HTTP Error 403: Forbidden")
        self.assertEqual(details.code, "ERR_HTTP_FORBIDDEN")
        self.assertEqual(details.action_type, "auth_setup")

    def test_cloudflare_403_still_wins_over_generic_403(self):
        details = classify_error(
            "HTTP Error 403: Forbidden; impersonate required for Cloudflare anti-bot challenge"
        )
        self.assertEqual(details.code, "ERR_CLOUDFLARE_403")

    def test_plain_429_still_maps_to_rate_limited_429(self):
        details = classify_error("HTTP Error 429: Too Many Requests")
        self.assertEqual(details.code, "ERR_RATE_LIMITED_429")

    def test_ffmpeg_postprocessing_failure_gets_dedicated_category(self):
        details = classify_error(
            "ERROR: Postprocessing: Error opening input files: Invalid data found when processing input"
        )
        self.assertEqual(details.code, "ERR_POSTPROCESS_FAILED")
        self.assertIn("FFmpeg", details.simple_message)
        self.assertEqual(details.action_type, "retry")


class FakeResponse:
    def __init__(self, url="", body=b"", headers=None):
        self._url = url
        self._body = body
        self.headers = headers or {}

    def geturl(self):
        return self._url

    def read(self, _n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class UpdateFallbackTests(unittest.TestCase):
    def test_api_403_falls_back_to_releases_page(self):
        import urllib.error

        api_error = urllib.error.HTTPError(
            updates.RELEASES_API, 403, "rate limit exceeded", hdrs={}, fp=None
        )
        html = (
            '<a href="/XerumGG/GGU_VDOD/releases/download/v9.9.9/GGU_VDOD-setup-v9.9.9.exe">x</a>'
        ).encode()

        def fake_urlopen(request, timeout=10):
            target = request.full_url if hasattr(request, "full_url") else request
            if "api.github.com" in target:
                raise api_error
            if target.rstrip("/").endswith("/releases/latest"):
                return FakeResponse(url="https://github.com/XerumGG/GGU_VDOD/releases/tag/v9.9.9")
            return FakeResponse(url=target, body=html)

        with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
            release = updates.fetch_latest_release()

        self.assertEqual(release["tag_name"], "v9.9.9")
        self.assertEqual(release["version_tuple"], (9, 9, 9))
        self.assertEqual(
            release["installer_url"],
            "https://github.com/XerumGG/GGU_VDOD/releases/download/v9.9.9/GGU_VDOD-setup-v9.9.9.exe",
        )

    def test_api_success_is_untouched(self):
        payload = (
            b'{"tag_name": "v1.2.3", "assets": [{"name": "GGU_VDOD-setup-v1.2.3.exe",'
            b' "browser_download_url": "https://x/s.exe", "size": 123,'
            b' "digest": "sha256:' + (b"a" * 64) + b'"}]}'
        )

        def fake_urlopen(request, timeout=10):
            return FakeResponse(url=request.full_url, body=payload)

        with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
            release = updates.fetch_latest_release()

        self.assertEqual(release["tag_name"], "v1.2.3")
        self.assertEqual(release["installer_size"], 123)
        self.assertEqual(release["sha256"], "a" * 64)

    def test_releases_page_no_asset_returns_none_and_encodes_tag(self):
        import urllib.error

        api_error = urllib.error.HTTPError(
            updates.RELEASES_API, 403, "rate limit exceeded", hdrs={}, fp=None
        )
        seen_urls = []

        def fake_urlopen(request, timeout=10):
            target = request.full_url if hasattr(request, "full_url") else request
            seen_urls.append(target)
            if "api.github.com" in target:
                raise api_error
            if target.rstrip("/").endswith("/releases/latest"):
                return FakeResponse(url="https://github.com/XerumGG/GGU_VDOD/releases/tag/v1.2.3%2Bbuild1")
            return FakeResponse(url=target, body=b"<html><body>No exe here</body></html>")

        with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
            release = updates.fetch_latest_release()

        self.assertIsNone(release["installer_url"])
        self.assertIn("v1.2.3%2Bbuild1", release["html_url"])
        self.assertTrue(any("expanded_assets/v1.2.3%2Bbuild1" in u for u in seen_urls))

    def test_both_api_and_fallback_failure_surface_both_reasons(self):
        def fake_urlopen(request, timeout=10):
            target = request.full_url if hasattr(request, "full_url") else request
            if "api.github.com" in target:
                raise RuntimeError("API 403 rate limit")
            raise RuntimeError("Fallback DNS failed")

        with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                updates.fetch_latest_release()

        msg = str(ctx.exception)
        self.assertIn("API 403 rate limit", msg)
        self.assertIn("Fallback DNS failed", msg)


class ChunkedResponse(FakeResponse):
    """Fake response that yields the body in small chunks like a real download."""

    def read(self, n=-1):
        if not self._body:
            return b""
        out, self._body = self._body[:64], self._body[64:]
        return out


class InstallerDownloadTests(unittest.TestCase):
    def _run_download(self, fake_urlopen, **kwargs):
        import tempfile

        dest = os.path.join(tempfile.gettempdir(), "ggu_test_setup.exe")
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except OSError:
            pass
        with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
            result = updates.download_installer("https://x/s.exe", dest, **kwargs)
        return dest, result

    def test_successful_download_reports_progress(self):
        seen = []
        body = b"MZ" + b"\x00" * 500

        def fake_urlopen(request, timeout=30):
            return ChunkedResponse(url=request.full_url, body=body,
                                   headers={"Content-Length": str(len(body))})

        dest, result = self._run_download(
            fake_urlopen, progress_cb=lambda done, total, speed: seen.append((done, total))
        )
        try:
            self.assertEqual(result, dest)
            self.assertTrue(seen)
            self.assertEqual(seen[-1][0], len(body))
        finally:
            os.remove(dest)

    def test_cancel_removes_partial_file(self):
        body = b"MZ" + b"\x00" * 500

        def fake_urlopen(request, timeout=30):
            return ChunkedResponse(url=request.full_url, body=body)

        import tempfile
        dest = os.path.join(tempfile.gettempdir(), "ggu_test_cancel.exe")
        with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(InterruptedError):
                updates.download_installer(
                    "https://x/s.exe", dest, should_stop=lambda: True
                )
        self.assertFalse(os.path.exists(dest))

    def test_stalled_connection_raises_timeout(self):
        body = b"MZ" + b"\x00" * 500

        def fake_urlopen(request, timeout=30):
            return ChunkedResponse(url=request.full_url, body=body)

        import tempfile
        dest = os.path.join(tempfile.gettempdir(), "ggu_test_stall.exe")
        try:
            with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
                with self.assertRaises(TimeoutError):
                    updates.download_installer(
                        "https://x/s.exe", dest, stall_deadline_s=0
                    )
        finally:
            if os.path.exists(dest):
                os.remove(dest)

    def test_zero_stall_deadline_is_deterministic(self):
        body = b"MZ" + b"\x00" * 500

        def fake_urlopen(request, timeout=30):
            return ChunkedResponse(url=request.full_url, body=body)

        dest = os.path.join(os.path.dirname(__file__), "_ggu_test_stall.exe")
        try:
            with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
                with self.assertRaises(TimeoutError):
                    updates.download_installer(
                        "https://x/s.exe", dest, stall_deadline_s=0
                    )
        finally:
            if os.path.exists(dest):
                os.remove(dest)

    def test_non_https_url_rejected(self):
        dest = os.path.join(tempfile.gettempdir(), "ggu_test_http.exe")
        for bad_url in ("http://x/s.exe", "file:///C:/setup.exe", "", "ftp://x/s.exe"):
            with self.subTest(url=bad_url):
                with self.assertRaises(ValueError):
                    updates.download_installer(bad_url, dest)
        self.assertFalse(os.path.exists(dest))

    def test_bounded_socket_timeout_and_read_timeout_stall(self):
        seen_timeouts = []

        class TimeoutResponse(FakeResponse):
            def read(self, n=-1):
                raise socket.timeout("timed out")

        def fake_urlopen(request, timeout=30):
            seen_timeouts.append(timeout)
            return TimeoutResponse(url=request.full_url)

        dest = os.path.join(tempfile.gettempdir(), "ggu_test_sock_stall.exe")
        clock = iter([0.0, 0.0, 12.0, 12.0])
        try:
            with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen), \
                    mock.patch("time.monotonic", side_effect=lambda: next(clock)):
                with self.assertRaises(TimeoutError):
                    updates.download_installer("https://x/s.exe", dest, stall_deadline_s=10)
            self.assertEqual(seen_timeouts, [10])
        finally:
            if os.path.exists(dest):
                os.remove(dest)

    def test_trickle_stall_detected(self):
        body = b"MZ" + b"\x00" * 500

        def fake_urlopen(request, timeout=30):
            return ChunkedResponse(url=request.full_url, body=body)

        dest = os.path.join(tempfile.gettempdir(), "ggu_test_trickle.exe")
        # Advance monotonic clock past stall_deadline_s=10 while transferring only 64 bytes
        clock = iter([0.0, 0.0, 11.0])
        try:
            with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen), \
                    mock.patch("time.monotonic", side_effect=lambda: next(clock)):
                with self.assertRaises(TimeoutError):
                    updates.download_installer("https://x/s.exe", dest, stall_deadline_s=10)
        finally:
            if os.path.exists(dest):
                os.remove(dest)

    def test_truncated_download_raises_connection_error(self):
        body = b"MZ" + b"\x00" * 100

        def fake_urlopen(request, timeout=30):
            return ChunkedResponse(
                url=request.full_url, body=body, headers={"Content-Length": "99999"}
            )

        dest = os.path.join(tempfile.gettempdir(), "ggu_test_trunc.exe")
        try:
            with mock.patch.object(updates.urllib.request, "urlopen", side_effect=fake_urlopen):
                with self.assertRaises(ConnectionError):
                    updates.download_installer("https://x/s.exe", dest)
            self.assertFalse(os.path.exists(dest))
        finally:
            if os.path.exists(dest):
                os.remove(dest)


class VerifyInstallerTests(unittest.TestCase):
    def test_missing_and_small_and_html_files_rejected(self):
        self.assertFalse(updates.verify_installer_file(""))
        self.assertFalse(updates.verify_installer_file(os.path.join(tempfile.gettempdir(), "nope.exe")))
        small = os.path.join(tempfile.gettempdir(), "ggu_small.exe")
        html = os.path.join(tempfile.gettempdir(), "ggu_html.exe")
        mz_only = os.path.join(tempfile.gettempdir(), "ggu_mz_only.exe")
        bad_lfanew = os.path.join(tempfile.gettempdir(), "ggu_bad_lfanew.exe")
        try:
            with open(small, "wb") as f:
                f.write(_make_pe_bytes(total_size=512))
            with open(html, "wb") as f:
                f.write(b"<html>Not Found</html>" + b" " * (6 * 1024 * 1024))
            with open(mz_only, "wb") as f:
                f.write(b"MZ" + b"\x00" * (6 * 1024 * 1024))
            with open(bad_lfanew, "wb") as f:
                f.write(_make_pe_bytes(e_lfanew=0x10, pe_sig=b""))
            self.assertFalse(updates.verify_installer_file(small))
            self.assertFalse(updates.verify_installer_file(html))
            self.assertFalse(updates.verify_installer_file(mz_only))
            self.assertFalse(updates.verify_installer_file(bad_lfanew))
        finally:
            for path in (small, html, mz_only, bad_lfanew):
                if os.path.exists(path):
                    os.remove(path)

    def test_realistic_installer_and_sha256_accepted_and_mismatch_rejected(self):
        path = os.path.join(tempfile.gettempdir(), "ggu_good.exe")
        data = _make_pe_bytes()
        digest = hashlib.sha256(data).hexdigest()
        try:
            with open(path, "wb") as f:
                f.write(data)
            self.assertTrue(updates.verify_installer_file(path))
            self.assertTrue(updates.verify_installer_file(path, expected_sha256=digest))
            self.assertTrue(updates.verify_installer_file(path, expected_sha256=f"sha256:{digest.upper()}"))
            self.assertFalse(updates.verify_installer_file(path, expected_sha256="0" * 64))
        finally:
            if os.path.exists(path):
                os.remove(path)


class UpdateBannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ggu_vdod.ui.qt.application import create_qt_application
        cls.app = create_qt_application([])

    def test_banner_uses_theme_colors_and_scales_with_font_zoom(self):
        import re
        from ggu_vdod.ui.qt.theme import THEME_PRESETS, apply_theme
        from ggu_vdod.ui.qt.update_banner import UpdateBanner

        apply_theme(self.app, THEME_PRESETS["Dark"], base_font_size=10)
        banner = UpdateBanner()
        dark_qss = banner.styleSheet()
        self.assertNotIn("#2a2a35", dark_qss)
        self.assertNotIn("#f0f0f0", dark_qss)
        self.assertIsNone(re.search(r"font-size:\s*\d+px", dark_qss))
        self.assertIn("10pt", dark_qss)

        for preset_name in ("White", "Light Grey"):
            expected_bg = THEME_PRESETS[preset_name]["panel_background"].lower()
            expected_fg = THEME_PRESETS[preset_name]["text"].lower()
            apply_theme(self.app, THEME_PRESETS[preset_name], base_font_size=14)
            self.app.processEvents()
            light_qss = banner.styleSheet()
            self.assertIn(expected_bg, light_qss.lower())
            self.assertIn(expected_fg, light_qss.lower())
            self.assertIn("14pt", light_qss)
            self.assertIsNone(re.search(r"font-size:\s*\d+px", light_qss))
            self.assertNotEqual(dark_qss, light_qss)

        banner.deleteLater()

    def test_install_guard_blocks_empty_installer_path(self):
        from ggu_vdod.ui.qt.update_banner import UpdateBanner

        banner = UpdateBanner()
        emitted = []
        banner.install_requested.connect(emitted.append)

        banner.show_ready("")
        banner._on_install_clicked()
        banner._on_primary_clicked()
        self.assertEqual(emitted, [])

        banner.show_ready(None)
        banner._on_install_clicked()
        banner._on_primary_clicked()
        self.assertEqual(emitted, [])

        banner.show_ready("C:/temp/setup.exe")
        banner._on_primary_clicked()
        self.assertEqual(emitted, ["C:/temp/setup.exe"])
        banner.deleteLater()


if __name__ == "__main__":
    unittest.main()
