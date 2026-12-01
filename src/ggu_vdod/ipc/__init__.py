"""Inter-process communication helpers for single-instance coordination."""

from .single_instance import compute_instance_socket_name

__all__ = ["SingleInstanceGuard", "compute_instance_socket_name"]


def __getattr__(name: str):
    """Lazily expose Qt-backed IPC classes without importing PySide6 eagerly."""
    if name == "SingleInstanceGuard":
        from .single_instance import SingleInstanceGuard

        return SingleInstanceGuard
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
