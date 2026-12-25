"""PySide6 user interface being migrated from the legacy Tk implementation."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .application import run_qt_application

__all__ = ["run_qt_application"]


def __getattr__(name: str):
    if name == "run_qt_application":
        from .application import run_qt_application

        globals()[name] = run_qt_application
        return run_qt_application
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted({*globals(), *__all__})
