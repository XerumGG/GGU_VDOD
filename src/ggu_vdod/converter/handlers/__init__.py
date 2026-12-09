"""Format handler plugin registry and discovery."""

from __future__ import annotations

import importlib
import inspect

from .base import BaseFormatHandler, has_module, lazy_import, which_binary

_HANDLER_MODULES: tuple[str, ...] = (
    "ffmpeg_handler",
    "image_handler",
    "vector_handler",
    "archive_handler",
    "document_handler",
    "spreadsheet_handler",
    "presentation_handler",
    "data_text_handler",
    "font_handler",
    "model3d_handler",
    "database_handler",
)


def discover_handlers(*, only_available: bool = False) -> list[BaseFormatHandler]:
    """Instantiate and return all registered BaseFormatHandler plugins sorted by priority."""
    handlers: list[BaseFormatHandler] = []
    seen_ids: set[str] = set()

    for mod_name in _HANDLER_MODULES:
        try:
            mod = importlib.import_module(f".{mod_name}", package=__name__)
        except ImportError:
            continue

        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if (
                issubclass(obj, BaseFormatHandler)
                and obj is not BaseFormatHandler
                and not inspect.isabstract(obj)
            ):
                instance = obj()
                if instance.id in seen_ids:
                    continue
                if only_available and not instance.is_available():
                    continue
                seen_ids.add(instance.id)
                handlers.append(instance)

    handlers.sort(key=lambda h: (h.priority, h.id))
    return handlers


__all__ = [
    "BaseFormatHandler",
    "discover_handlers",
    "has_module",
    "lazy_import",
    "which_binary",
]
