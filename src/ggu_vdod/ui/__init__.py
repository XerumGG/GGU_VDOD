"""Desktop windows, dialogs, panels, themes, and reusable PySide6 widgets."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .qt.application import create_qt_application, run_qt_application
    from .qt.main_window import QtMainWindow

__all__ = ["create_qt_application", "run_qt_application", "QtMainWindow"]

_LAZY_EXPORTS = {
    "create_qt_application": (".qt.application", "create_qt_application"),
    "run_qt_application": (".qt.application", "run_qt_application"),
    "QtMainWindow": (".qt.main_window", "QtMainWindow"),
}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module_name, attr_name = target
    value = getattr(import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__():
    return sorted({*globals(), *__all__})
