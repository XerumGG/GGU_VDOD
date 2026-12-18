"""Auto-discovery loader for QA harness suite modules."""

from __future__ import annotations

import importlib
import pkgutil


def discover_suites() -> list[str]:
    """Import every ``*.py`` suite module in this package via ``pkgutil.iter_modules``.

    Returns the list of imported module names in discovery order.
    """
    imported: list[str] = []
    for module_info in pkgutil.iter_modules(__path__):
        if module_info.name.startswith("_"):
            continue
        full_name = f"{__name__}.{module_info.name}"
        importlib.import_module(full_name)
        imported.append(full_name)
    return imported


__all__ = ["discover_suites"]
