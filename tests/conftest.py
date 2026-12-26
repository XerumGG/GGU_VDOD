"""Global pytest fixtures ensuring tests never read or mutate live user config/data."""

import os

import pytest


@pytest.fixture(scope="session", autouse=True)
def _retain_qt_application():
    """Keep the Qt application alive across function-scoped widget fixtures.

    Qt does not support repeatedly destroying and recreating QApplication in one
    process. A strong session reference also keeps cached Qt resources valid.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance() or QApplication([])
    yield application


@pytest.fixture(autouse=True)
def _isolate_default_appdata(monkeypatch, tmp_path):
    """Redirect LOCALAPPDATA/APPDATA/XDG_CONFIG_HOME to a per-test temp directory."""
    local_root = tmp_path / "pytest_localappdata"
    roaming_root = tmp_path / "pytest_appdata"
    xdg_root = tmp_path / "pytest_xdg"
    local_root.mkdir(parents=True, exist_ok=True)
    roaming_root.mkdir(parents=True, exist_ok=True)
    xdg_root.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("LOCALAPPDATA", str(local_root))
    monkeypatch.setenv("APPDATA", str(roaming_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_root))

    from ggu_vdod.config import paths

    monkeypatch.setattr(paths, "_ACTIVE_CONFIG_DIR", None)
    monkeypatch.setattr(paths, "_ACTIVE_PROFILE", "")

    from ggu_vdod.auth.service import reset_auth_service_for_tests
    from ggu_vdod.core.pacing import reset_domain_pacer

    reset_auth_service_for_tests(unlocked=True)
    reset_domain_pacer()
    yield
    try:
        from tests import _cleanup_qt_widgets

        _cleanup_qt_widgets(delete_tooltip=False)
    except Exception:
        pass
    reset_domain_pacer()
    reset_auth_service_for_tests(unlocked=True)
