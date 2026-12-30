"""Tests for packaging, build scripts, CI workflow, and version synchronization."""

import ast
import importlib.util
from pathlib import Path
import re
import sys
import tempfile
import tomllib
import types
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.core import version as version_mod


class PackagingAndVersionTests(unittest.TestCase):
    def test_version_py_and_pyproject_are_in_sync(self):
        pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = pyproject["project"]

        expected_pkg = f"{version_mod.MAJOR}.{version_mod.MINOR}.{version_mod.PATCH}"
        expected_dev = f"{expected_pkg}.dev{version_mod.BUILD}"
        expected_label = f"#{version_mod.BUILD:03d} Development build : v{expected_pkg}"

        self.assertEqual(version_mod.PACKAGE_VERSION, expected_pkg)
        self.assertEqual(version_mod.DEVELOPMENT_BUILD_LABEL, expected_label)
        self.assertEqual(project["version"], expected_dev)

        dev_deps = project["optional-dependencies"]["dev"]
        self.assertTrue(any(dep.startswith("pytest") for dep in dev_deps))
        self.assertTrue(any(dep.startswith("pyinstaller") for dep in dev_deps))
        self.assertTrue(any(dep.startswith("ruff") for dep in dev_deps))
        self.assertEqual(project["gui-scripts"]["ggu-vdod"], "ggu_vdod.app:main")

    def test_requirements_txt_matches_pyproject_dependencies(self):
        pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        reqs = [
            line.strip()
            for line in (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(reqs, pyproject["project"]["dependencies"])

    def test_build_exe_ps1_has_no_hardcoded_paths_and_uses_spec(self):
        content = (PROJECT_ROOT / "build_exe.ps1").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"d:[\\/]GGU_VDOD", content, re.IGNORECASE),
            "build_exe.ps1 must not contain hardcoded d:\\GGU_VDOD paths",
        )
        self.assertIn("$PSScriptRoot", content)
        self.assertIn("Join-Path", content)
        self.assertIn("GGU_NO_PAUSE", content)
        self.assertIn("GGU_VDOD.spec", content)
        self.assertIn("PyInstaller", content)

    def test_pyinstaller_spec_is_valid_and_complete(self):
        spec_path = PROJECT_ROOT / "GGU_VDOD.spec"
        spec_text = spec_path.read_text(encoding="utf-8")
        ast.parse(spec_text, filename=str(spec_path))

        for expected_token in (
            "locales",
            "qjs.exe",
            "PySide6",
            "yt_dlp",
            "curl_cffi",
            "ggu_vdod.ui.qt.update_banner",
            "ggu_vdod.ui.qt.plugins_page",
            "ggu_vdod.core.deps",
            "ggu_vdod.core.plugins",
            "bundled_deps_catalog.json",
            "bundled_plugins_catalog.json",
            "ggu_vdod.download.model",
            "assets",
            "icon.ico",
        ):
            self.assertIn(expected_token, spec_text)

        captured: dict[str, object] = {}

        class _StubAnalysis:
            def __init__(self, scripts, **kwargs):
                self.scripts = scripts
                self.pure = []
                self.binaries = list(kwargs.get("binaries", [])) + [
                    ("PySide6\\plugins\\imageformats\\qpdf.dll", "fake/PySide6/plugins/imageformats/qpdf.dll", "BINARY"),
                    ("PySide6\\Qt6Pdf.dll", "fake/PySide6/Qt6Pdf.dll", "BINARY"),
                    ("PySide6\\plugins\\platforminputcontexts\\qtvirtualkeyboardplugin.dll", "fake/qtvkb.dll", "BINARY"),
                    ("PySide6\\Qt6Quick.dll", "fake/PySide6/Qt6Quick.dll", "BINARY"),
                    ("PySide6\\Qt6Qml.dll", "fake/PySide6/Qt6Qml.dll", "BINARY"),
                    ("PySide6\\Qt6OpenGL.dll", "fake/PySide6/Qt6OpenGL.dll", "BINARY"),
                    ("PySide6\\Qt6Core.dll", "fake/PySide6/Qt6Core.dll", "BINARY"),
                    ("PySide6\\plugins\\iconengines\\qsvgicon.dll", "fake/qsvgicon.dll", "BINARY"),
                ]
                self.datas = kwargs.get("datas", [])
                captured["analysis"] = self
                captured["analysis_scripts"] = scripts
                captured["analysis_kwargs"] = kwargs

        def _stub_pyz(*args, **kwargs):
            return ("PYZ", args, kwargs)

        def _stub_exe(*args, **kwargs):
            captured["exe_kwargs"] = kwargs
            return ("EXE", args, kwargs)

        def _stub_collect(*args, **kwargs):
            captured["collect_kwargs"] = kwargs
            return ("COLLECT", args, kwargs)

        fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
        collected_pkgs: list[str] = []

        def _fake_collect_all(pkg):
            collected_pkgs.append(pkg)
            if pkg == "qframelesswindow":
                return (
                    [
                        ("qframelesswindow/__init__.py", "qframelesswindow"),
                        ("qframelesswindow/webengine/__init__.py", "qframelesswindow/webengine"),
                    ],
                    [],
                    ["qframelesswindow", "qframelesswindow.webengine", "qframelesswindow.windows"],
                )
            return ([(f"{pkg}_data", pkg)], [], [pkg])

        fake_hooks.collect_all = _fake_collect_all
        fake_utils = types.ModuleType("PyInstaller.utils")
        fake_utils.hooks = fake_hooks
        fake_pyinstaller = types.ModuleType("PyInstaller")
        fake_pyinstaller.utils = fake_utils

        saved_modules = {
            name: sys.modules.get(name)
            for name in ("PyInstaller", "PyInstaller.utils", "PyInstaller.utils.hooks")
        }
        try:
            sys.modules["PyInstaller"] = fake_pyinstaller
            sys.modules["PyInstaller.utils"] = fake_utils
            sys.modules["PyInstaller.utils.hooks"] = fake_hooks

            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_root = Path(tmpdir)
                (tmp_root / "bin").mkdir()
                (tmp_root / "bin" / "qjs.exe").write_bytes(b"MZ")
                (tmp_root / "assets" / "branding").mkdir(parents=True)
                (tmp_root / "assets" / "branding" / "icon.ico").write_bytes(b"ICO")

                ns = {
                    "SPECPATH": str(tmp_root),
                    "Analysis": _StubAnalysis,
                    "PYZ": _stub_pyz,
                    "EXE": _stub_exe,
                    "COLLECT": _stub_collect,
                }
                exec(compile(spec_text, str(spec_path), "exec"), ns)

                analysis_kwargs = captured["analysis_kwargs"]
                self.assertEqual(analysis_kwargs["pathex"], ["src"])
                self.assertNotIn("PySide6", collected_pkgs)
                self.assertEqual(collected_pkgs, ["yt_dlp", "curl_cffi", "qframelesswindow"])
                self.assertIn("ggu_vdod.ui.qt.update_banner", analysis_kwargs["hiddenimports"])
                self.assertIn("ggu_vdod.ui.qt.plugins_page", analysis_kwargs["hiddenimports"])
                self.assertIn("ggu_vdod.download.model", analysis_kwargs["hiddenimports"])

                # Targeted Qt modules (including QtXml used by qframelesswindow) must be listed,
                # while unused heavy Qt modules and qframelesswindow.webengine must be excluded.
                hidden = set(analysis_kwargs["hiddenimports"])
                excludes = set(analysis_kwargs["excludes"])
                for qt_mod in (
                    "PySide6.QtCore",
                    "PySide6.QtGui",
                    "PySide6.QtWidgets",
                    "PySide6.QtSvg",
                    "PySide6.QtNetwork",
                    "PySide6.QtXml",
                    "shiboken6",
                ):
                    self.assertIn(qt_mod, hidden, f"Missing required Qt module: {qt_mod}")
                self.assertNotIn("PySide6.QtPrintSupport", hidden)
                self.assertNotIn("qframelesswindow.webengine", hidden)
                self.assertFalse(
                    any("webengine" in str(src).lower() or "webengine" in str(dest).lower()
                        for src, dest in analysis_kwargs["datas"]),
                    "qframelesswindow.webengine data must be filtered out",
                )
                for excluded_mod in (
                    "qframelesswindow.webengine",
                    "PySide6.QtWebEngineCore",
                    "PySide6.QtWebEngineWidgets",
                    "PySide6.QtWebEngineQuick",
                    "PySide6.QtQuick",
                    "PySide6.QtQml",
                    "PySide6.Qt3DCore",
                    "PySide6.Qt3DRender",
                    "PySide6.QtPdf",
                    "PySide6.QtPdfWidgets",
                    "PySide6.QtCharts",
                    "PySide6.QtDesigner",
                    "PySide6.QtMultimedia",
                    "PySide6.QtMultimediaWidgets",
                    "PySide6.QtPrintSupport",
                ):
                    self.assertIn(excluded_mod, excludes, f"Missing exclusion: {excluded_mod}")

                # Every converter, deps, and plugins module and every declared hiddenimport must be valid/present
                for pkg_name, pkg_root in (
                    ("converter", SOURCE_ROOT / "ggu_vdod" / "converter"),
                    ("core.deps", SOURCE_ROOT / "ggu_vdod" / "core" / "deps"),
                    ("core.plugins", SOURCE_ROOT / "ggu_vdod" / "core" / "plugins"),
                ):
                    pkg_modules = []
                    for py_path in sorted(pkg_root.rglob("*.py")):
                        rel = py_path.relative_to(SOURCE_ROOT).with_suffix("")
                        parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
                        pkg_modules.append(".".join(parts))
                    missing_pkg = [m for m in pkg_modules if m not in hidden]
                    self.assertEqual(
                        missing_pkg,
                        [],
                        f"{pkg_name} modules missing from GGU_VDOD.spec: {missing_pkg}",
                    )

                missing_specs = [
                    m for m in analysis_kwargs["hiddenimports"]
                    if m not in {"PySide6", "yt_dlp", "curl_cffi", "qframelesswindow"}
                    and importlib.util.find_spec(m) is None
                ]
                self.assertEqual(missing_specs, [], f"Invalid/unresolvable hiddenimports in GGU_VDOD.spec: {missing_specs}")
                self.assertTrue(
                    any("locales" in src and dest == "ggu_vdod/locales" for src, dest in analysis_kwargs["datas"])
                )
                for expected_src, expected_dest in (
                    ("src/ggu_vdod/core/deps/bundled_deps_catalog.json", "ggu_vdod/core/deps"),
                    ("src/ggu_vdod/core/plugins/bundled_plugins_catalog.json", "ggu_vdod/core/plugins"),
                ):
                    self.assertTrue(
                        (PROJECT_ROOT / expected_src).is_file(),
                        f"Expected bundled catalog file does not exist: {expected_src}",
                    )
                    self.assertIn(
                        (expected_src, expected_dest),
                        analysis_kwargs["datas"],
                        f"Missing bundled catalog data entry in GGU_VDOD.spec: {(expected_src, expected_dest)}",
                    )
                pruned_names = {Path(str(entry[0])).name.lower() for entry in captured["analysis"].binaries}
                for unwanted_dll in (
                    "qpdf.dll",
                    "qt6pdf.dll",
                    "qtvirtualkeyboardplugin.dll",
                    "qt6quick.dll",
                    "qt6qml.dll",
                    "qt6opengl.dll",
                ):
                    self.assertNotIn(unwanted_dll, pruned_names)
                self.assertIn("qt6core.dll", pruned_names)
                self.assertIn("qsvgicon.dll", pruned_names)

                self.assertFalse(
                    any(Path(src).name.lower() == "qjs.exe" for src, _dest in analysis_kwargs["binaries"]),
                    "GGU_VDOD.spec must not duplicate qjs.exe into _internal/bin",
                )
                build_script_text = (PROJECT_ROOT / "build_exe.ps1").read_text(encoding="utf-8")
                workflow_text = (PROJECT_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
                for marker in ("ffmpeg.exe", "ffprobe.exe", "qjs.exe"):
                    self.assertIn(marker, build_script_text)
                    self.assertIn(marker, workflow_text)
                self.assertEqual(
                    captured["exe_kwargs"]["icon"],
                    str(tmp_root / "assets" / "branding" / "icon.ico"),
                )

                # Without icon.ico or qjs.exe, spec falls back to icon=None cleanly
                (tmp_root / "assets" / "branding" / "icon.ico").unlink()
                (tmp_root / "bin" / "qjs.exe").unlink()
                captured.clear()
                collected_pkgs.clear()
                exec(compile(spec_text, str(spec_path), "exec"), {
                    "SPECPATH": str(tmp_root),
                    "Analysis": _StubAnalysis,
                    "PYZ": _stub_pyz,
                    "EXE": _stub_exe,
                    "COLLECT": _stub_collect,
                })
                self.assertIsNone(captured["exe_kwargs"]["icon"])
        finally:
            for name, orig in saved_modules.items():
                if orig is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = orig

    def test_inno_setup_iss_publisher_and_fallback_version(self):
        iss_lines = (PROJECT_ROOT / "installer" / "GGU_VDOD.iss").read_text(encoding="utf-8").splitlines()
        publisher_lines = [line for line in iss_lines if line.startswith("AppPublisher=")]
        self.assertEqual(publisher_lines, ["AppPublisher=XerumGG"])
        version_lines = [line for line in iss_lines if line.startswith("#define AppVersion ")]
        self.assertEqual(version_lines, [f'#define AppVersion "{version_mod.PACKAGE_VERSION}"'])

    def test_release_workflow_ci_and_tag_check(self):
        workflow_text = (PROJECT_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertNotIn("v0.2.10", workflow_text)
        self.assertIn("GGU_MainBranch", workflow_text)
        self.assertIn("pull_request:", workflow_text)
        self.assertIn("3.11", workflow_text)
        self.assertIn("3.12", workflow_text)
        self.assertIn("pytest", workflow_text)
        self.assertIn("PACKAGE_VERSION", workflow_text)
        self.assertIn("$tagMatch.Groups['candidate'].Success", workflow_text)
        self.assertNotIn("$Matches.candidate -ne ''", workflow_text)
        self.assertIn("GGU_VDOD.spec", workflow_text)


if __name__ == "__main__":
    unittest.main()
