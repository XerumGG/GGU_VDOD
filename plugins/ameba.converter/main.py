"""Official built-in Local Converter plugin wrapper (zero top-level PySide6 imports)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ggu_vdod.core.plugins.sdk import AmebaPlugin, PluginContext


class Plugin(AmebaPlugin):
    """Wraps the Local Converter workspace widget and exposes its Ctrl+K command."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._open_callback: Callable[[], Any] | None = None
        self._widget_factory: Callable[[PluginContext], Any] | None = None

    def bind_host(
        self,
        *,
        open_callback: Callable[[], Any] | None = None,
        widget_factory: Callable[[PluginContext], Any] | None = None,
    ) -> None:
        """Bind host window callbacks without coupling core activation to PySide6."""
        self._open_callback = open_callback
        self._widget_factory = widget_factory

    def _open_workspace(self) -> None:
        if callable(self._open_callback):
            self._open_callback()

    def on_activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        ctx.commands.register(
            "open_converter",
            ctx.i18n.t("cmd_open", "Open Local Converter"),
            self._open_workspace,
            subtitle="Switch to Local Converter workspace",
        )

    def create_widget(self, ctx: PluginContext) -> Any:
        if callable(self._widget_factory):
            return self._widget_factory(ctx)
        from ggu_vdod.ui.qt.converter_widget import ConverterWorkspaceWidget

        return ConverterWorkspaceWidget(plugin_ctx=ctx)

    def on_deactivate(self) -> None:
        self._ctx = None
        self._open_callback = None
        self._widget_factory = None
