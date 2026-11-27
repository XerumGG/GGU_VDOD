"""Smoke tests for the structural migration.

These tests deliberately avoid creating a GUI window or performing network
downloads. They verify that the source package and compatibility launcher stay
connected while implementation is extracted in follow-up commits.
"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))


class ProjectLayoutTests(unittest.TestCase):
    def test_application_entry_point_imports(self):
        from ggu_vdod.app import main

        self.assertTrue(callable(main))

    def test_lazy_package_main_entry_point_and_missing_attr(self):
        import ggu_vdod
        from ggu_vdod import main
        from ggu_vdod.app import main as app_main

        self.assertIs(main, app_main)
        with self.assertRaises(AttributeError):
            _ = ggu_vdod.nonexistent_symbol

    def test_headless_imports_do_not_load_pyside6(self):
        script = (
            "import sys; "
            f"sys.path.insert(0, {str(SOURCE_ROOT)!r}); "
            "import ggu_vdod; "
            "import ggu_vdod.download.engine; "
            "import ggu_vdod.services.errors; "
            "import ggu_vdod.services.i18n; "
            "loaded = [m for m in sys.modules if m == 'PySide6' or m.startswith('PySide6.')]; "
            "assert not loaded, f'Unexpected PySide6 modules loaded: {loaded}'"
        )
        with tempfile.TemporaryDirectory() as tmp_appdata:
            env = os.environ.copy()
            env["LOCALAPPDATA"] = tmp_appdata
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"stdout={result.stdout}\nstderr={result.stderr}",
        )

    def test_main_window_is_in_ui_package(self):
        from ggu_vdod.ui import QtMainWindow

        self.assertTrue(issubclass(QtMainWindow, object))

    def test_expected_source_packages_exist(self):
        for relative_path in (
            "core/__init__.py",
            "config/__init__.py",
            "download/__init__.py",
            "conversion/__init__.py",
            "preview/__init__.py",
            "plugins/__init__.py",
            "services/__init__.py",
            "ui/__init__.py",
        ):
            self.assertTrue((SOURCE_ROOT / "ggu_vdod" / relative_path).is_file())


if __name__ == "__main__":
    unittest.main()
