"""Pure-Python conversion graph, TraversionGraph (Bidirectional Dijkstra), and legacy compat."""

from __future__ import annotations

from dataclasses import dataclass
import functools
import heapq
import inspect
import math
from pathlib import Path
import shutil
import tempfile
import threading
from typing import Any, Callable, Iterable

from .models import (
    ConversionCancelledError,
    ConversionEdge as ModelConversionEdge,
    ConversionError,
    ConversionRoute as ModelConversionRoute,
    FormatCategory,
)
from .registry import FormatRegistry, canon_ext, get_default_registry

_EXT_ALIASES: dict[str, str] = {
    "JPEG": "JPG",
    "JPE": "JPG",
    "TIF": "TIFF",
    "HTM": "HTML",
    "MARKDOWN": "MD",
    "MK3D": "MKV",
    "MKA": "MKV",
    "GZIP": "GZ",
}

_RICH_DOC_CATEGORIES = frozenset(
    {
        FormatCategory.DOCUMENT,
        FormatCategory.SPREADSHEET,
        FormatCategory.PRESENTATION,
    }
)


def normalize_ext(ext: str | None) -> str:
    """Normalize a file extension or format token to canonical uppercase without leading dots."""
    if not ext:
        return ""
    cleaned = str(ext).strip().lstrip(".").upper()
    if not cleaned:
        return ""
    return _EXT_ALIASES.get(cleaned, cleaned)


def shorten_middle(text: str, max_len: int = 28) -> str:
    """Shorten text in the middle using an ellipsis when longer than max_len."""
    raw = str(text or "")
    if max_len <= 0:
        return ""
    if len(raw) <= max_len:
        return raw
    if max_len == 1:
        return "…"
    if max_len == 2:
        return raw[0] + "…"
    keep = max_len - 1
    head = (keep + 1) // 2
    tail = keep // 2
    return f"{raw[:head]}…{raw[-tail:]}" if tail > 0 else f"{raw[:head]}…"


# ---------------------------------------------------------------------------
# TraversionGraph (Bidirectional Dijkstra + LRU Cache + Destructive Bridge Guard)
# ---------------------------------------------------------------------------


class TraversionGraph:
    """Weighted directed format conversion graph with Bidirectional Dijkstra routing."""

    def __init__(
        self,
        registry: FormatRegistry | None = None,
        *,
        max_hops: int = 5,
    ) -> None:
        self._registry = registry or get_default_registry()
        self._max_hops = max(1, int(max_hops))
        self._adj: dict[str, list[ModelConversionEdge]] = {}
        self._rev_adj: dict[str, list[ModelConversionEdge]] = {}
        self._dead_ends: set[tuple[str, str, str]] = set()
        self._find_route_cached = functools.lru_cache(maxsize=4096)(self._find_route_impl)
        self._reachable_cached = functools.lru_cache(maxsize=512)(self._reachable_impl)
        self._reachable_routes_cached = functools.lru_cache(maxsize=256)(self._reachable_routes_impl)

    @property
    def registry(self) -> FormatRegistry:
        return self._registry

    @property
    def max_hops(self) -> int:
        return self._max_hops

    def _invalidate_caches(self) -> None:
        self._find_route_cached.cache_clear()
        self._reachable_cached.cache_clear()
        self._reachable_routes_cached.cache_clear()

    def clear(self) -> None:
        """Remove all registered edges and clear routing caches."""
        self._adj.clear()
        self._rev_adj.clear()
        self._dead_ends.clear()
        self._invalidate_caches()

    def add_dead_end(self, src_ext: str, dst_ext: str, handler_id: str = "") -> None:
        """Temporarily block a failed edge (or all handlers for src->dst when handler_id is empty)."""
        src = self._registry.resolve_alias(src_ext) or canon_ext(src_ext)
        dst = self._registry.resolve_alias(dst_ext) or canon_ext(dst_ext)
        if src and dst:
            self._dead_ends.add((src, dst, (handler_id or "").strip().lower()))
            self._invalidate_caches()

    def clear_dead_ends(self) -> None:
        """Clear all recorded temporary dead-end hops."""
        if self._dead_ends:
            self._dead_ends.clear()
            self._invalidate_caches()

    def _is_dead_end_edge(self, edge: ModelConversionEdge) -> bool:
        if not self._dead_ends:
            return False
        hid = edge.handler_id.strip().lower()
        return (edge.src, edge.dst, hid) in self._dead_ends or (edge.src, edge.dst, "") in self._dead_ends

    def add_edge(self, edge: ModelConversionEdge) -> None:
        """Register a directed conversion edge and invalidate caches."""
        src = canon_ext(edge.src)
        dst = canon_ext(edge.dst)
        if not src or not dst:
            raise ValueError("ConversionEdge src and dst must be non-empty")
        normalized = ModelConversionEdge(
            src=src,
            dst=dst,
            handler_id=edge.handler_id,
            cost=max(0.0, float(edge.cost)),
            supports_gpu=bool(edge.supports_gpu),
            is_remux=bool(edge.is_remux),
            is_lossless=bool(edge.is_lossless),
            is_wrapper=bool(getattr(edge, "is_wrapper", False)),
        )
        self._adj.setdefault(src, []).append(normalized)
        self._rev_adj.setdefault(dst, []).append(normalized)
        self._invalidate_caches()

    def add_edges(self, edges: Iterable[ModelConversionEdge]) -> None:
        """Batch-register edges and invalidate caches once."""
        for edge in edges:
            src = canon_ext(edge.src)
            dst = canon_ext(edge.dst)
            if not src or not dst:
                continue
            normalized = ModelConversionEdge(
                src=src,
                dst=dst,
                handler_id=edge.handler_id,
                cost=max(0.0, float(edge.cost)),
                supports_gpu=bool(edge.supports_gpu),
                is_remux=bool(edge.is_remux),
                is_lossless=bool(edge.is_lossless),
                is_wrapper=bool(getattr(edge, "is_wrapper", False)),
            )
            self._adj.setdefault(src, []).append(normalized)
            self._rev_adj.setdefault(dst, []).append(normalized)
        self._invalidate_caches()

    def edges_from(self, src_ext: str) -> tuple[ModelConversionEdge, ...]:
        return tuple(self._adj.get(canon_ext(src_ext), ()))

    def all_edges(self) -> tuple[ModelConversionEdge, ...]:
        out: list[ModelConversionEdge] = []
        for edges in self._adj.values():
            out.extend(edges)
        return tuple(out)

    def all_reachable_formats(self) -> frozenset[str]:
        """Return all canonical extensions participating in at least one graph edge."""
        return frozenset(self._adj.keys()) | frozenset(self._rev_adj.keys())

    def _category_of(self, ext: str) -> FormatCategory | None:
        fmt = self._registry.get(ext)
        return fmt.category if fmt is not None else None

    def _is_lossless_format(self, ext: str) -> bool:
        fmt = self._registry.get(ext)
        return bool(fmt.is_lossless) if fmt is not None else False

    def _can_be_intermediate(self, ext: str) -> bool:
        fmt = self._registry.get(ext)
        if fmt is None:
            return True
        if getattr(fmt, "is_dead_end", False) or not getattr(fmt, "is_intermediate", True):
            return False
        return True

    def _is_destructive_bridge(
        self,
        src_cat: FormatCategory | None,
        bridge_ext: str,
        dst_cat: FormatCategory | None,
    ) -> bool:
        """Forbid destructive bridges (e.g. docx->png->pdf, image->video->audio, non-intermediate nodes)."""
        if not self._can_be_intermediate(bridge_ext):
            return True
        bridge_cat = self._category_of(bridge_ext)
        if (
            bridge_cat == FormatCategory.IMAGE
            and src_cat != FormatCategory.IMAGE
            and dst_cat != FormatCategory.IMAGE
        ):
            return True
        if bridge_cat == FormatCategory.VIDEO and (
            (src_cat == FormatCategory.IMAGE and dst_cat == FormatCategory.AUDIO)
            or (src_cat == FormatCategory.AUDIO and dst_cat == FormatCategory.IMAGE)
        ):
            return True
        return False

    def _edge_effective_cost(
        self,
        edge: ModelConversionEdge,
        prefer_engine: str,
        *,
        src_cat: FormatCategory | None,
        dst_cat: FormatCategory | None,
        bridge_ext: str | None = None,
    ) -> float:
        cost = edge.cost
        if edge.is_wrapper:
            cost += 4.0
        if prefer_engine and prefer_engine != "auto":
            hid = edge.handler_id.strip().lower()
            if hid != prefer_engine and prefer_engine not in hid:
                cost += 100.0
        if bridge_ext is not None:
            if not edge.is_lossless and not self._is_lossless_format(bridge_ext):
                cost += 2.5
            if (
                bridge_ext == "txt"
                and src_cat in _RICH_DOC_CATEGORIES
                and dst_cat in _RICH_DOC_CATEGORIES
            ):
                cost += 50.0
        return cost

    def find_path(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
    ) -> ModelConversionRoute | None:
        """Alias of find_route() matching p2r3/convert naming conventions."""
        return self.find_route(src_ext, dst_ext, prefer_engine=prefer_engine, max_hops=max_hops)

    def find_route(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
    ) -> ModelConversionRoute | None:
        """Find the optimal conversion route using cached Bidirectional Dijkstra."""
        src = self._registry.resolve_alias(src_ext) or canon_ext(src_ext)
        dst = self._registry.resolve_alias(dst_ext) or canon_ext(dst_ext)
        if not src or not dst:
            return None
        pref = (prefer_engine or "auto").strip().lower()
        hops_limit = self._max_hops if max_hops is None else max(1, int(max_hops))
        return self._find_route_cached(src, dst, pref, hops_limit)

    def _find_route_impl(
        self,
        src: str,
        dst: str,
        pref: str,
        max_hops: int,
    ) -> ModelConversionRoute | None:
        if src == dst:
            self_edges = [e for e in self._adj.get(src, ()) if e.dst == dst]
            if self_edges:
                best = min(
                    self_edges,
                    key=lambda e: (
                        self._edge_effective_cost(e, pref, src_cat=None, dst_cat=None),
                        e.cost,
                        e.handler_id,
                    ),
                )
                return ModelConversionRoute(
                    src=src,
                    dst=dst,
                    edges=(best,),
                    total_cost=round(best.cost, 6),
                )
            if src in self._registry or src in self._adj or src in self._rev_adj:
                copy_edge = ModelConversionEdge(
                    src=src,
                    dst=dst,
                    handler_id="copy",
                    cost=0.1,
                    supports_gpu=False,
                    is_remux=True,
                    is_lossless=True,
                )
                return ModelConversionRoute(
                    src=src,
                    dst=dst,
                    edges=(copy_edge,),
                    total_cost=0.1,
                )
            return None

        if src not in self._adj or dst not in self._rev_adj:
            return None

        if (
            src == "xyz"
            and dst == "stl"
            and not any(e.dst == "stl" for e in self._adj.get("xyz", ()))
        ):
            return None

        src_cat = self._category_of(src)
        dst_cat = self._category_of(dst)

        # Bidirectional Dijkstra state:
        # heap entries: (eff_cost, steps, real_cost, seq, node, edges_tuple, visited_frozenset)
        seq = 0
        fwd_heap: list[tuple[float, int, float, int, str, tuple[ModelConversionEdge, ...], frozenset[str]]] = [
            (0.0, 0, 0.0, seq, src, (), frozenset({src}))
        ]
        bwd_heap: list[tuple[float, int, float, int, str, tuple[ModelConversionEdge, ...], frozenset[str]]] = [
            (0.0, 0, 0.0, seq, dst, (), frozenset({dst}))
        ]

        fwd_best: dict[str, float] = {src: 0.0}
        bwd_best: dict[str, float] = {dst: 0.0}
        fwd_states: dict[str, list[tuple[float, int, float, tuple[ModelConversionEdge, ...], frozenset[str]]]] = {
            src: [(0.0, 0, 0.0, (), frozenset({src}))]
        }
        bwd_states: dict[str, list[tuple[float, int, float, tuple[ModelConversionEdge, ...], frozenset[str]]]] = {
            dst: [(0.0, 0, 0.0, (), frozenset({dst}))]
        }

        best_mu = math.inf
        best_key: tuple[float, int, float] | None = None
        best_edges: tuple[ModelConversionEdge, ...] | None = None
        best_real_cost = 0.0

        def _try_join(
            node: str,
            f_eff: float,
            f_steps: int,
            f_real: float,
            f_edges: tuple[ModelConversionEdge, ...],
            f_vis: frozenset[str],
            b_eff: float,
            b_steps: int,
            b_real: float,
            b_edges_rev: tuple[ModelConversionEdge, ...],
            b_vis: frozenset[str],
        ) -> None:
            nonlocal best_mu, best_key, best_edges, best_real_cost
            total_steps = f_steps + b_steps
            if total_steps == 0 or total_steps > max_hops:
                return
            if not (f_vis - {node}).isdisjoint(b_vis - {node}):
                return
            total_eff = f_eff + b_eff
            total_real = f_real + b_real
            cand_key = (total_eff, total_steps, total_real)
            if best_key is None or cand_key < best_key:
                best_key = cand_key
                best_mu = total_eff
                best_edges = f_edges + tuple(reversed(b_edges_rev))
                best_real_cost = total_real

        while fwd_heap or bwd_heap:
            if fwd_heap and bwd_heap:
                if fwd_heap[0][0] + bwd_heap[0][0] > best_mu + 1e-9:
                    break
                expand_fwd = fwd_heap[0][0] <= bwd_heap[0][0]
            elif fwd_heap:
                if fwd_heap[0][0] > best_mu + 1e-9:
                    break
                expand_fwd = True
            else:
                if bwd_heap[0][0] > best_mu + 1e-9:
                    break
                expand_fwd = False

            if expand_fwd:
                f_eff, f_steps, f_real, _, u, f_edges, f_vis = heapq.heappop(fwd_heap)
                if f_eff > best_mu + 1e-9:
                    continue
                if u in bwd_states:
                    for b_eff, b_steps, b_real, b_edges_rev, b_vis in bwd_states[u]:
                        _try_join(u, f_eff, f_steps, f_real, f_edges, f_vis, b_eff, b_steps, b_real, b_edges_rev, b_vis)
                if f_steps >= max_hops:
                    continue
                for edge in self._adj.get(u, ()):
                    if self._is_dead_end_edge(edge):
                        continue
                    v = edge.dst
                    if v in f_vis:
                        continue
                    is_bridge = v != dst
                    if edge.is_wrapper and is_bridge:
                        continue
                    if is_bridge and self._is_destructive_bridge(src_cat, v, dst_cat):
                        continue
                    step_eff = self._edge_effective_cost(
                        edge,
                        pref,
                        src_cat=src_cat,
                        dst_cat=dst_cat,
                        bridge_ext=v if is_bridge else None,
                    )
                    next_eff = f_eff + step_eff
                    if next_eff > best_mu + 1e-9:
                        continue
                    next_steps = f_steps + 1
                    next_real = f_real + edge.cost
                    next_edges = f_edges + (edge,)
                    next_vis = f_vis | {v}
                    prev_best = fwd_best.get(v)
                    if prev_best is None or next_eff <= prev_best + 1e-9:
                        if prev_best is None or next_eff < prev_best:
                            fwd_best[v] = next_eff
                        fwd_states.setdefault(v, []).append(
                            (next_eff, next_steps, next_real, next_edges, next_vis)
                        )
                        if v in bwd_states:
                            for b_eff, b_steps, b_real, b_edges_rev, b_vis in bwd_states[v]:
                                _try_join(
                                    v,
                                    next_eff,
                                    next_steps,
                                    next_real,
                                    next_edges,
                                    next_vis,
                                    b_eff,
                                    b_steps,
                                    b_real,
                                    b_edges_rev,
                                    b_vis,
                                )
                        seq += 1
                        heapq.heappush(
                            fwd_heap,
                            (next_eff, next_steps, next_real, seq, v, next_edges, next_vis),
                        )
            else:
                b_eff, b_steps, b_real, _, u, b_edges_rev, b_vis = heapq.heappop(bwd_heap)
                if b_eff > best_mu + 1e-9:
                    continue
                if u in fwd_states:
                    for f_eff, f_steps, f_real, f_edges, f_vis in fwd_states[u]:
                        _try_join(u, f_eff, f_steps, f_real, f_edges, f_vis, b_eff, b_steps, b_real, b_edges_rev, b_vis)
                if b_steps >= max_hops:
                    continue
                for edge in self._rev_adj.get(u, ()):
                    if self._is_dead_end_edge(edge):
                        continue
                    v = edge.src
                    if v in b_vis:
                        continue
                    if edge.is_wrapper and b_steps > 0:
                        continue
                    is_bridge = v != src
                    if is_bridge and self._is_destructive_bridge(src_cat, v, dst_cat):
                        continue
                    step_eff = self._edge_effective_cost(
                        edge,
                        pref,
                        src_cat=src_cat,
                        dst_cat=dst_cat,
                        bridge_ext=v if is_bridge else None,
                    )
                    next_eff = b_eff + step_eff
                    if next_eff > best_mu + 1e-9:
                        continue
                    next_steps = b_steps + 1
                    next_real = b_real + edge.cost
                    next_edges_rev = b_edges_rev + (edge,)
                    next_vis = b_vis | {v}
                    prev_best = bwd_best.get(v)
                    if prev_best is None or next_eff <= prev_best + 1e-9:
                        if prev_best is None or next_eff < prev_best:
                            bwd_best[v] = next_eff
                        bwd_states.setdefault(v, []).append(
                            (next_eff, next_steps, next_real, next_edges_rev, next_vis)
                        )
                        if v in fwd_states:
                            for f_eff, f_steps, f_real, f_edges, f_vis in fwd_states[v]:
                                _try_join(
                                    v,
                                    f_eff,
                                    f_steps,
                                    f_real,
                                    f_edges,
                                    f_vis,
                                    next_eff,
                                    next_steps,
                                    next_real,
                                    next_edges_rev,
                                    next_vis,
                                )
                        seq += 1
                        heapq.heappush(
                            bwd_heap,
                            (next_eff, next_steps, next_real, seq, v, next_edges_rev, next_vis),
                        )

        if best_edges is None:
            return None

        return ModelConversionRoute(
            src=src,
            dst=dst,
            edges=best_edges,
            total_cost=round(best_real_cost, 6),
        )

    def reachable_targets(
        self,
        src_ext: str,
        *,
        max_hops: int | None = None,
        include_wrappers: bool = True,
    ) -> frozenset[str]:
        """Return cached frozenset of all reachable target extensions from src_ext."""
        src = self._registry.resolve_alias(src_ext) or canon_ext(src_ext)
        if not src:
            return frozenset()
        hops_limit = self._max_hops if max_hops is None else max(1, int(max_hops))
        return self._reachable_cached(src, hops_limit, bool(include_wrappers))

    def _reachable_impl(self, src: str, max_hops: int, include_wrappers: bool) -> frozenset[str]:
        reachable: set[str] = set()
        if src in self._registry or src in self._adj or src in self._rev_adj:
            reachable.add(src)
        src_cat = self._category_of(src)

        best_depth: dict[str, int] = {src: 0}
        queue: list[tuple[int, str]] = [(0, src)]
        head = 0
        while head < len(queue):
            depth, u = queue[head]
            head += 1
            if depth >= max_hops:
                continue
            for edge in self._adj.get(u, ()):
                if self._is_dead_end_edge(edge):
                    continue
                if edge.is_wrapper and not include_wrappers:
                    continue
                v = edge.dst
                v_cat = self._category_of(v)
                if u != src and self._is_destructive_bridge(src_cat, u, v_cat):
                    continue
                reachable.add(v)
                if edge.is_wrapper or not self._can_be_intermediate(v):
                    # Terminal sink / non-intermediate format: reachable directly, do not expand past it.
                    continue
                if src_cat != FormatCategory.IMAGE and v_cat == FormatCategory.IMAGE:
                    continue
                next_depth = depth + 1
                prev = best_depth.get(v)
                if prev is None or next_depth < prev:
                    best_depth[v] = next_depth
                    queue.append((next_depth, v))
        return frozenset(reachable)

    def reachable_routes(
        self,
        src_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
        include_wrappers: bool = True,
    ) -> dict[str, ModelConversionRoute]:
        """Return optimal route to every reachable target from src_ext via single-source Dijkstra."""
        src = self._registry.resolve_alias(src_ext) or canon_ext(src_ext)
        if not src:
            return {}
        pref = (prefer_engine or "auto").strip().lower()
        hops_limit = self._max_hops if max_hops is None else max(1, int(max_hops))
        return dict(self._reachable_routes_cached(src, pref, hops_limit, bool(include_wrappers)))

    def _reachable_routes_impl(
        self,
        src: str,
        pref: str,
        max_hops: int,
        include_wrappers: bool,
    ) -> tuple[tuple[str, ModelConversionRoute], ...]:
        routes: dict[str, ModelConversionRoute] = {}
        self_route = self._find_route_impl(src, src, pref, max_hops)
        if self_route is not None:
            routes[src] = self_route

        if src not in self._adj:
            return tuple(routes.items())

        src_cat = self._category_of(src)
        best_target_key: dict[str, tuple[float, int, float]] = {}
        best_expand: dict[str, float] = {src: 0.0}
        seq = 0
        heap: list[tuple[float, int, float, int, str, tuple[ModelConversionEdge, ...], frozenset[str]]] = [
            (0.0, 0, 0.0, seq, src, (), frozenset({src}))
        ]

        while heap:
            eff_cost, steps, real_cost, _, u, path_edges, visited = heapq.heappop(heap)
            if eff_cost > best_expand.get(u, math.inf) + 1e-9:
                continue
            if steps >= max_hops:
                continue

            for edge in self._adj.get(u, ()):
                if self._is_dead_end_edge(edge):
                    continue
                if edge.is_wrapper and not include_wrappers:
                    continue
                v = edge.dst
                if v in visited:
                    continue
                dst_cat = self._category_of(v)
                if u != src and self._is_destructive_bridge(src_cat, u, dst_cat):
                    continue
                step_eff = self._edge_effective_cost(
                    edge,
                    pref,
                    src_cat=src_cat,
                    dst_cat=dst_cat,
                    bridge_ext=None,
                )
                cand_eff = eff_cost + step_eff
                cand_steps = steps + 1
                cand_real = real_cost + edge.cost
                cand_edges = path_edges + (edge,)
                cand_key = (cand_eff, cand_steps, cand_real)

                prev_target = best_target_key.get(v)
                if prev_target is None or cand_key < prev_target:
                    best_target_key[v] = cand_key
                    routes[v] = ModelConversionRoute(
                        src=src,
                        dst=v,
                        edges=cand_edges,
                        total_cost=round(cand_real, 6),
                    )

                if edge.is_wrapper or cand_steps >= max_hops:
                    continue
                if not self._can_be_intermediate(v):
                    continue
                if src_cat != FormatCategory.IMAGE and dst_cat == FormatCategory.IMAGE:
                    continue

                bridge_eff = eff_cost + self._edge_effective_cost(
                    edge,
                    pref,
                    src_cat=src_cat,
                    dst_cat=dst_cat,
                    bridge_ext=v,
                )
                if bridge_eff < best_expand.get(v, math.inf) - 1e-9:
                    best_expand[v] = bridge_eff
                    seq += 1
                    heapq.heappush(
                        heap,
                        (bridge_eff, cand_steps, cand_real, seq, v, cand_edges, visited | {v}),
                    )

        return tuple(routes.items())

    @staticmethod
    def describe_route(route: ModelConversionRoute | ConversionRoute | None) -> str:
        """Return a concise UI-ready description such as 'Direct · FFmpeg' or '2 steps: MD → HTML → PDF'."""
        if route is None or not route.edges:
            return "Unavailable"
        hops = [h.upper() for h in route.hops]
        engines = [e for e in route.engines]
        if route.steps == 1:
            eng = engines[0] if engines else "Native"
            edge0 = route.edges[0]
            if getattr(edge0, "is_remux", False):
                return f"Direct remux · {eng}"
            if getattr(edge0, "is_wrapper", False):
                return f"Wrap · {eng}"
            return f"Direct · {eng}"
        chain = " → ".join(hops)
        return f"{route.steps} steps: {chain}"

    def route_info(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
        max_hops: int | None = None,
    ) -> dict[str, Any] | None:
        """Return structured metadata for the best route from src_ext to dst_ext."""
        route = self.find_route(src_ext, dst_ext, prefer_engine=prefer_engine, max_hops=max_hops)
        if route is None:
            return None
        return {
            "src": route.src,
            "dst": route.dst,
            "hops": route.hops,
            "engines": route.engines,
            "steps": route.steps,
            "total_cost": route.total_cost,
            "is_direct": route.steps == 1,
            "is_remux": all(bool(getattr(e, "is_remux", False)) for e in route.edges),
            "is_lossless": all(bool(getattr(e, "is_lossless", False)) for e in route.edges),
            "is_wrapper": any(bool(getattr(e, "is_wrapper", False)) for e in route.edges),
            "label": self.describe_route(route),
        }


# ---------------------------------------------------------------------------
# Legacy ConversionGraph & Catalog (preserved for backward compatibility)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FormatSpec:
    """Target format metadata for the Universal Converter catalog."""

    ext: str
    category: FormatCategory | str
    engine: str
    description: str = ""


TARGET_CATALOG: tuple[FormatSpec, ...] = (
    FormatSpec("MP4", "Video", "FFmpeg", "MPEG-4 Part 14 video container"),
    FormatSpec("MKV", "Video", "FFmpeg", "Matroska multimedia container"),
    FormatSpec("WEBM", "Video", "FFmpeg", "WebM VP9/AV1 open video"),
    FormatSpec("MOV", "Video", "FFmpeg", "Apple QuickTime movie container"),
    FormatSpec("GIF", "Image", "Pillow", "Animated or static Graphics Interchange Format"),
    FormatSpec("MP3", "Audio", "FFmpeg", "MPEG-1/2 Audio Layer III"),
    FormatSpec("WAV", "Audio", "FFmpeg", "Uncompressed PCM waveform audio"),
    FormatSpec("FLAC", "Audio", "FFmpeg", "Free Lossless Audio Codec"),
    FormatSpec("OPUS", "Audio", "FFmpeg", "Low-latency Opus interactive audio"),
    FormatSpec("PNG", "Image", "Pillow", "Lossless Portable Network Graphics"),
    FormatSpec("JPG", "Image", "Pillow", "JPEG compressed raster image"),
    FormatSpec("WEBP", "Image", "Pillow", "Modern WebP raster image"),
    FormatSpec("ICO", "Image", "Pillow", "Windows multi-resolution icon"),
    FormatSpec("SVG", "Vector", "vtracer", "Scalable Vector Graphics"),
    FormatSpec("PDF", "Document", "Pillow", "Portable Document Format"),
    FormatSpec("DOCX", "Document", "Pandoc", "Microsoft Word OpenXML document"),
    FormatSpec("JSON", "Data", "Stdlib", "JavaScript Object Notation"),
    FormatSpec("CSV", "Data", "Stdlib", "Comma-separated tabular data"),
    FormatSpec("XML", "Data", "Stdlib", "Extensible Markup Language"),
    FormatSpec("MD", "Document", "Stdlib", "Markdown formatted text"),
    FormatSpec("HTML", "Document", "Stdlib", "HyperText Markup Language"),
    FormatSpec("TXT", "Document", "Stdlib", "Plain UTF-8 text"),
    FormatSpec("ZIP", "Archive", "Stdlib", "ZIP compressed archive"),
)


@dataclass(frozen=True)
class ConversionEdge:
    """Legacy directed transformation edge between two normalized format extensions."""

    src_ext: str
    dst_ext: str
    cost: float
    engine: str
    handler: Callable[..., Any]
    is_lossless: bool = False


@dataclass(frozen=True)
class ConversionRoute:
    """Resolved single-hop or multi-hop path from source to target extension."""

    src_ext: str
    dst_ext: str
    edges: tuple[ConversionEdge, ...]
    hops: tuple[str, ...]
    engines: tuple[str, ...]
    total_cost: float
    steps: int


def _direct_copy_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    """Copy a file directly when source and target formats match without transcoding."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, dst_path)
    return dst_path


def _invoke_handler(
    handler: Callable[..., Any],
    src_path: Path,
    dst_path: Path,
    step_options: dict[str, Any],
) -> Path:
    """Invoke a 2-arg or 3-arg edge handler and verify output creation."""
    try:
        sig = inspect.signature(handler)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        accepts_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (TypeError, ValueError):
        params = []
        accepts_varargs = True

    if accepts_varargs or len(params) >= 3:
        result = handler(src_path, dst_path, step_options)
    else:
        result = handler(src_path, dst_path)

    out_path = Path(result) if result is not None else dst_path
    if not out_path.is_file():
        raise ConversionError(f"Conversion handler did not produce output file: {out_path}")
    return out_path


class ConversionGraph:
    """Directed weighted format conversion graph supporting Dijkstra routing."""

    def __init__(self, catalog: tuple[FormatSpec, ...] = TARGET_CATALOG) -> None:
        self._formats: dict[str, FormatSpec] = {}
        self._edges: dict[str, list[ConversionEdge]] = {}
        for spec in catalog:
            self.register_format(spec)

    def register_format(self, spec: FormatSpec) -> None:
        ext = normalize_ext(spec.ext)
        if not ext:
            raise ValueError("FormatSpec.ext must be non-empty")
        normalized = FormatSpec(
            ext=ext,
            category=spec.category,
            engine=spec.engine,
            description=spec.description,
        )
        self._formats[ext] = normalized

    def formats(self) -> tuple[FormatSpec, ...]:
        return tuple(self._formats.values())

    def get_format(self, ext: str) -> FormatSpec | None:
        return self._formats.get(normalize_ext(ext))

    def add_edge(self, edge: ConversionEdge) -> None:
        src = normalize_ext(edge.src_ext)
        dst = normalize_ext(edge.dst_ext)
        if not src or not dst:
            raise ValueError("ConversionEdge src_ext and dst_ext must be non-empty")
        normalized_edge = ConversionEdge(
            src_ext=src,
            dst_ext=dst,
            cost=float(edge.cost),
            engine=edge.engine,
            handler=edge.handler,
            is_lossless=bool(edge.is_lossless),
        )
        self._edges.setdefault(src, []).append(normalized_edge)

    def edges_from(self, src_ext: str) -> tuple[ConversionEdge, ...]:
        return tuple(self._edges.get(normalize_ext(src_ext), ()))

    def all_edges(self) -> tuple[ConversionEdge, ...]:
        out: list[ConversionEdge] = []
        for edges in self._edges.values():
            out.extend(edges)
        return tuple(out)

    def _is_known_format(self, ext: str) -> bool:
        if ext in self._formats or ext in self._edges:
            return True
        return any(e.dst_ext == ext for edges in self._edges.values() for e in edges)

    @staticmethod
    def _effective_edge_cost(edge: ConversionEdge, pref: str) -> float:
        if not pref or pref == "auto":
            return edge.cost
        engine_lower = edge.engine.strip().lower()
        if engine_lower == pref or pref in engine_lower:
            return edge.cost
        return edge.cost + 100.0

    def find_route(
        self,
        src_ext: str,
        dst_ext: str,
        *,
        prefer_engine: str = "auto",
    ) -> ConversionRoute | None:
        src = normalize_ext(src_ext)
        dst = normalize_ext(dst_ext)
        if not src or not dst:
            return None

        pref = (prefer_engine or "auto").strip().lower()

        if src == dst:
            self_edges = [e for e in self._edges.get(src, ()) if e.dst_ext == dst]
            if self_edges:
                best = min(
                    self_edges,
                    key=lambda e: (self._effective_edge_cost(e, pref), e.cost, e.engine),
                )
                return ConversionRoute(
                    src_ext=src,
                    dst_ext=dst,
                    edges=(best,),
                    hops=(src, dst),
                    engines=(best.engine,),
                    total_cost=best.cost,
                    steps=1,
                )
            if self._is_known_format(src):
                copy_edge = ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=0.1,
                    engine="Copy",
                    handler=_direct_copy_handler,
                    is_lossless=True,
                )
                return ConversionRoute(
                    src_ext=src,
                    dst_ext=dst,
                    edges=(copy_edge,),
                    hops=(src, dst),
                    engines=(copy_edge.engine,),
                    total_cost=copy_edge.cost,
                    steps=1,
                )
            return None

        seq = 0
        heap: list[tuple[float, int, float, int, str, tuple[ConversionEdge, ...]]] = [
            (0.0, 0, 0.0, seq, src, ())
        ]
        best_state: dict[str, tuple[float, int, float]] = {src: (0.0, 0, 0.0)}

        while heap:
            eff_cost, steps, real_cost, _, node, path_edges = heapq.heappop(heap)
            if node == dst and path_edges:
                hops = (src,) + tuple(e.dst_ext for e in path_edges)
                engines = tuple(e.engine for e in path_edges)
                return ConversionRoute(
                    src_ext=src,
                    dst_ext=dst,
                    edges=path_edges,
                    hops=hops,
                    engines=engines,
                    total_cost=round(real_cost, 6),
                    steps=len(path_edges),
                )

            recorded = best_state.get(node)
            if recorded is not None and (eff_cost, steps, real_cost) > recorded:
                continue

            for edge in self._edges.get(node, ()):
                if edge.dst_ext == node:
                    continue
                next_eff = eff_cost + self._effective_edge_cost(edge, pref)
                next_steps = steps + 1
                next_real = real_cost + edge.cost
                state = (next_eff, next_steps, next_real)
                prev = best_state.get(edge.dst_ext)
                if prev is None or state < prev:
                    best_state[edge.dst_ext] = state
                    seq += 1
                    heapq.heappush(
                        heap,
                        (next_eff, next_steps, next_real, seq, edge.dst_ext, path_edges + (edge,)),
                    )

        return None

    def reachable_targets(
        self,
        src_ext: str,
        *,
        prefer_engine: str = "auto",
    ) -> set[str]:
        src = normalize_ext(src_ext)
        if not src:
            return set()
        reachable: set[str] = set()
        for fmt in self._formats:
            if self.find_route(src, fmt, prefer_engine=prefer_engine) is not None:
                reachable.add(fmt)
        return reachable

    @staticmethod
    def _wait_if_paused(
        pause_event: threading.Event | None,
        cancel_event: threading.Event | None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelledError("Conversion cancelled")
        while pause_event is not None and pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise ConversionCancelledError("Conversion cancelled")
            threading.Event().wait(0.1)
        if cancel_event is not None and cancel_event.is_set():
            raise ConversionCancelledError("Conversion cancelled")

    def execute_route(
        self,
        src_path: Path | str,
        dst_path: Path | str,
        *,
        prefer_engine: str = "auto",
        options: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        progress_cb: Callable[[float, str], None] | None = None,
        log_cb: Callable[[str], None] | None = None,
    ) -> Path:
        src = Path(src_path)
        dst = Path(dst_path)
        opts = dict(options or {})

        if not src.is_file():
            raise ConversionError(f"Source file does not exist: {src}")

        self._wait_if_paused(pause_event, cancel_event)

        src_ext = normalize_ext(opts.get("src_ext") or src.suffix)
        if not src_ext:
            from .probe import detect_format_by_magic

            src_ext = normalize_ext(detect_format_by_magic(src))
        dst_ext = normalize_ext(opts.get("dst_ext") or dst.suffix)
        if not src_ext or not dst_ext:
            raise ConversionError(f"Unable to resolve source/target extension ({src_ext!r} -> {dst_ext!r})")

        route = self.find_route(src_ext, dst_ext, prefer_engine=prefer_engine)
        if route is None:
            raise ConversionError(f"No conversion route available from {src_ext} to {dst_ext}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        if log_cb is not None:
            log_cb(
                f"[Graph] Route {' -> '.join(route.hops)} "
                f"({route.steps} step{'s' if route.steps != 1 else ''}, "
                f"engines: {', '.join(route.engines)})"
            )

        tmp_ctx = tempfile.TemporaryDirectory(prefix="ggu_conv_")
        try:
            tmp_dir = Path(tmp_ctx.name)
            current_input = src
            total_steps = len(route.edges)

            for idx, edge in enumerate(route.edges):
                self._wait_if_paused(pause_event, cancel_event)
                is_last = idx == total_steps - 1
                step_target = (
                    tmp_dir / f"step_{idx + 1}_final.{edge.dst_ext.lower()}"
                    if is_last
                    else tmp_dir / f"step_{idx + 1}.{edge.dst_ext.lower()}"
                )

                def _step_progress(
                    frac: float,
                    detail: str = "",
                    _idx: int = idx,
                    _edge: ConversionEdge = edge,
                ) -> None:
                    if progress_cb is None:
                        return
                    raw_val = float(frac)
                    if raw_val > 1.0:
                        raw_val /= 100.0
                    clamped = max(0.0, min(1.0, raw_val))
                    overall = ((_idx + clamped) / total_steps) * 100.0
                    label = detail or f"{_edge.engine}: {_edge.src_ext} -> {_edge.dst_ext}"
                    progress_cb(overall, label)

                if progress_cb is not None:
                    _step_progress(0.0, f"{edge.engine}: {edge.src_ext} -> {edge.dst_ext}")
                if log_cb is not None:
                    log_cb(f"[Step {idx + 1}/{total_steps}] {edge.src_ext} -> {edge.dst_ext} via {edge.engine}")

                step_options = dict(opts)
                step_options.update(
                    {
                        "_cancel_event": cancel_event,
                        "_pause_event": pause_event,
                        "_progress_cb": _step_progress,
                        "_log_cb": log_cb,
                        "_step_index": idx,
                        "_total_steps": total_steps,
                        "_src_ext": edge.src_ext,
                        "_dst_ext": edge.dst_ext,
                        "_engine": edge.engine,
                        "_temp_dir": tmp_dir,
                    }
                )

                produced = _invoke_handler(edge.handler, current_input, step_target, step_options)
                self._wait_if_paused(pause_event, cancel_event)
                current_input = produced

                if progress_cb is not None:
                    _step_progress(1.0, f"{edge.engine}: {edge.src_ext} -> {edge.dst_ext}")

            if os_samefile_safe(src, dst):
                raise ConversionError(f"Refusing to overwrite source file: {dst}")

            if dst.exists():
                dst.unlink()
            try:
                shutil.move(str(current_input), str(dst))
            except OSError:
                shutil.copy2(current_input, dst)

            if not dst.is_file():
                raise ConversionError(f"Failed to materialize output file: {dst}")

            if log_cb is not None:
                log_cb(f"[Done] Saved {dst}")
            return dst
        finally:
            try:
                tmp_ctx.cleanup()
            except OSError:
                shutil.rmtree(tmp_ctx.name, ignore_errors=True)


def os_samefile_safe(path_a: Path, path_b: Path) -> bool:
    """Return True when two paths resolve to the exact same existing file."""
    try:
        return path_a.exists() and path_b.exists() and path_a.resolve() == path_b.resolve()
    except OSError:
        return False


__all__ = [
    "ConversionCancelledError",
    "ConversionEdge",
    "ConversionError",
    "ConversionGraph",
    "ConversionRoute",
    "FormatCategory",
    "FormatSpec",
    "TARGET_CATALOG",
    "TraversionGraph",
    "normalize_ext",
    "os_samefile_safe",
    "shorten_middle",
]
