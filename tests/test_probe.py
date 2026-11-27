"""Unit tests for FFprobe media inspection service module."""

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.services import probe as probe_service
from ggu_vdod.services.probe import (
    format_duration_seconds, get_ffprobe_binary_path, parse_fraction_fps,
    parse_time_str_to_seconds, probe_media_file,
)


def test_ffprobe_binary_path(tmp_path, monkeypatch):
    fake_exe = tmp_path / "ffprobe.exe"
    monkeypatch.setattr(probe_service, "get_default_ffprobe_path", lambda: str(fake_exe))

    assert get_ffprobe_binary_path() is None

    fake_exe.write_bytes(b"")
    resolved = get_ffprobe_binary_path()
    assert resolved == str(fake_exe)
    assert resolved.endswith("ffprobe.exe")


class TestFFprobeService(unittest.TestCase):
    """Test FFprobe output parsing and error handling."""

    def test_parse_fraction_fps(self):
        self.assertEqual(parse_fraction_fps("60/1"), "60")
        self.assertEqual(parse_fraction_fps("30000/1001"), "29.97")
        self.assertEqual(parse_fraction_fps("0/0"), "—")

    def test_format_duration_seconds(self):
        self.assertEqual(format_duration_seconds(125), "02:05")
        self.assertEqual(format_duration_seconds(3665), "01:01:05")
        self.assertEqual(format_duration_seconds(None), "—")

    def test_parse_time_str_to_seconds(self):
        self.assertEqual(parse_time_str_to_seconds("10s"), 10.0)
        self.assertEqual(parse_time_str_to_seconds("180s"), 180.0)
        self.assertEqual(parse_time_str_to_seconds("1:30"), 90.0)
        self.assertEqual(parse_time_str_to_seconds("00:01:30"), 90.0)
        self.assertEqual(parse_time_str_to_seconds("1m30s"), 90.0)
        self.assertEqual(parse_time_str_to_seconds("2.5m"), 150.0)
        self.assertEqual(parse_time_str_to_seconds("90"), 90.0)
        self.assertIsNone(parse_time_str_to_seconds(""))
        self.assertIsNone(parse_time_str_to_seconds("invalid"))

    def test_probe_media_invalid_file(self):
        res = probe_media_file("non_existent_file_path_123.mp4")
        self.assertFalse(res.get("success"))
        self.assertIn("error", res)


if __name__ == "__main__":
    unittest.main()
