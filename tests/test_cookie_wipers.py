"""Unit tests for Phase 4 temporary cookie database wiper helpers."""

from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.config import paths as config_paths
from ggu_vdod.services.cookies import get_temp_cookies_dir, purge_all_temporary_cookie_files


def test_temp_cookies_dir_and_purge(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(config_paths, "get_config_dir", lambda: str(tmp_path))

    tmp_dir = get_temp_cookies_dir()
    assert tmp_dir.exists()
    assert tmp_dir == tmp_path / "temp_cookies"

    test_file = tmp_dir / "dummy_cookies.sqlite"
    test_file.write_text("dummy database content", encoding="utf-8")
    assert test_file.exists()

    purged_count = purge_all_temporary_cookie_files()
    assert purged_count >= 1
    assert not test_file.exists()
