"""GGU_VDOD desktop media downloader."""

__all__ = ["main"]


def __getattr__(name: str):
    """Lazily load the GUI entry point without pulling PySide6 on package import."""
    if name == "main":
        from .app import main

        return main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
