"""High-level UniversalConverter facade wiring FormatRegistry, TraversionGraph, handlers, and ConversionPipeline."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any, Callable

from .graph import TraversionGraph
from .handlers import BaseFormatHandler, discover_handlers
from .models import ConversionRoute, FileFormat, FormatCategory
from .pipeline import ConversionPipeline
from .registry import FormatRegistry, canon_ext, get_default_registry


@dataclass(frozen=True)
class TargetOption:
    """Rich reachable target descriptor returned by UniversalConverter.search_targets()."""

    fmt: FileFormat | None
    ext: str
    name: str
    category: str
    route: ConversionRoute
    steps: int
    engines: tuple[str, ...]
    label: str
    is_direct: bool
    is_remux: bool
    is_wrapper: bool
    is_popular: bool


class UniversalConverter:
    """Unified multi-hop universal file converter modeled on p2r3/convert."""

    def __init__(
        self,
        *,
        registry: FormatRegistry | None = None,
        graph: TraversionGraph | None = None,
        pipeline: ConversionPipeline | None = None,
        handlers: list[BaseFormatHandler] | None = None,
        max_hops: int = 5,
    ) -> None:
        self.registry: FormatRegistry = registry or get_default_registry()
        self.graph: TraversionGraph = graph or TraversionGraph(registry=self.registry, max_hops=max_hops)
        self.pipeline: ConversionPipeline = pipeline or ConversionPipeline(graph=self.graph, registry=self.registry)
        discovered = list(handlers) if handlers is not None else discover_handlers(only_available=True)
        self.handlers: tuple[BaseFormatHandler, ...] = tuple(discovered)

        if graph is None:
            all_edges = []
            for handler in self.handlers:
                self.pipeline.register_handler(handler.id, handler)
                all_edges.extend(handler.discover_edges(self.registry))
            self.graph.add_edges(all_edges)
        else:
            for handler in self.handlers:
                self.pipeline.register_handler(handler.id, handler)

    def find_route(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
    ) -> ConversionRoute | None:
        return self.graph.find_route(src_ext, dst_ext, prefer_engine=prefer_engine, max_hops=max_hops)

    def find_path(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
    ) -> ConversionRoute | None:
        return self.graph.find_path(src_ext, dst_ext, prefer_engine=prefer_engine, max_hops=max_hops)

    def reachable_targets(
        self,
        src_ext: str,
        *,
        max_hops: int | None = None,
        include_wrappers: bool = True,
    ) -> frozenset[str]:
        return self.graph.reachable_targets(src_ext, max_hops=max_hops, include_wrappers=include_wrappers)

    def reachable_routes(
        self,
        src_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
        include_wrappers: bool = True,
    ) -> dict[str, ConversionRoute]:
        return self.graph.reachable_routes(
            src_ext,
            prefer_engine=prefer_engine,
            max_hops=max_hops,
            include_wrappers=include_wrappers,
        )

    def all_reachable_formats(self) -> frozenset[str]:
        return self.graph.all_reachable_formats()

    def describe_route(self, route: ConversionRoute | None) -> str:
        return self.graph.describe_route(route)

    def route_info(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
    ) -> dict[str, Any] | None:
        return self.graph.route_info(src_ext, dst_ext, prefer_engine=prefer_engine, max_hops=max_hops)

    def search_targets(
        self,
        src_ext: str,
        query: str = "",
        category: FormatCategory | str | None = None,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
        include_wrappers: bool = True,
    ) -> list[TargetOption]:
        """Return sorted reachable target options for *src_ext*, filtered by live search & category."""
        src_canon = self.registry.resolve_alias(src_ext) or canon_ext(src_ext)
        routes = self.reachable_routes(
            src_canon,
            prefer_engine=prefer_engine,
            max_hops=max_hops,
            include_wrappers=include_wrappers,
        )
        q = (query or "").strip().lower().lstrip(".")
        cat_filter = ""
        if category is not None:
            cat_filter = category.value.lower() if isinstance(category, FormatCategory) else str(category).strip().lower()
            if cat_filter == "all":
                cat_filter = ""

        options: list[TargetOption] = []
        for dst_ext, route in routes.items():
            fmt = self.registry.get(dst_ext)
            name = fmt.name if fmt is not None else dst_ext.upper()
            cat = fmt.category.value if fmt is not None else "Other"
            aliases = fmt.aliases if fmt is not None else ()
            is_popular = bool(fmt.is_popular) if fmt is not None else False

            if cat_filter and cat.lower() != cat_filter:
                continue
            if q:
                hay = f"{dst_ext} {name.lower()} {cat.lower()} {' '.join(aliases)}"
                if q not in hay:
                    continue

            is_wrapper = any(bool(getattr(e, "is_wrapper", False)) for e in route.edges)
            is_remux = all(bool(getattr(e, "is_remux", False)) for e in route.edges)
            options.append(
                TargetOption(
                    fmt=fmt,
                    ext=dst_ext,
                    name=name,
                    category=cat,
                    route=route,
                    steps=route.steps,
                    engines=route.engines,
                    label=self.describe_route(route),
                    is_direct=(route.steps == 1),
                    is_remux=is_remux,
                    is_wrapper=is_wrapper,
                    is_popular=is_popular,
                )
            )

        # Sort: exact query match first, then non-wrapper direct popular, direct, multi-hop, wrappers last
        options.sort(
            key=lambda o: (
                0 if (q and o.ext == q) else 1,
                1 if o.is_wrapper else 0,
                0 if o.is_direct else 1,
                0 if o.is_popular else 1,
                o.steps,
                o.route.total_cost,
                o.ext,
            )
        )
        return options

    def execute(
        self,
        src_path: Path | str,
        dst_path: Path | str,
        *,
        src_ext: str | None = None,
        dst_ext: str | None = None,
        route: ConversionRoute | None = None,
        accelerator: str = "auto",
        prefer_engine: str = "auto",
        options: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
        log_cb: Callable[[str], None] | None = None,
    ) -> Path:
        return self.pipeline.execute(
            src_path,
            dst_path,
            src_ext=src_ext,
            dst_ext=dst_ext,
            route=route,
            accelerator=accelerator,
            prefer_engine=prefer_engine,
            options=options,
            cancel_event=cancel_event,
            pause_event=pause_event,
            progress_cb=progress_cb,
            log_cb=log_cb,
        )


_SINGLETON_LOCK = threading.Lock()
_DEFAULT_CONVERTER: UniversalConverter | None = None


def build_universal_converter(*, max_hops: int = 5, registry: FormatRegistry | None = None) -> UniversalConverter:
    """Build a fresh UniversalConverter with all available handlers discovered."""
    return UniversalConverter(registry=registry, max_hops=max_hops)


def get_universal_converter(*, refresh: bool = False) -> UniversalConverter:
    """Return the shared thread-safe UniversalConverter singleton."""
    global _DEFAULT_CONVERTER
    with _SINGLETON_LOCK:
        if _DEFAULT_CONVERTER is None or refresh:
            _DEFAULT_CONVERTER = build_universal_converter()
        return _DEFAULT_CONVERTER


__all__ = [
    "TargetOption",
    "UniversalConverter",
    "build_universal_converter",
    "get_universal_converter",
]
