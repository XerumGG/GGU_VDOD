"""Regression tests for pre-normalized integer-ID TraversionGraph routing & caching."""

from __future__ import annotations

import functools
import heapq
import math
from pathlib import Path
import sys
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from ggu_vdod.converter.engine import build_universal_converter
from ggu_vdod.converter.graph import TraversionGraph
from ggu_vdod.converter.models import (
    ConversionEdge,
    ConversionRoute,
    FileFormat,
    FormatCategory,
)
from ggu_vdod.converter.registry import FormatRegistry, canon_ext

_RICH_DOC_CATEGORIES = frozenset(
    {
        FormatCategory.DOCUMENT,
        FormatCategory.SPREADSHEET,
        FormatCategory.PRESENTATION,
    }
)


def _reference_find_route(
    graph: TraversionGraph,
    src_ext: str,
    dst_ext: str,
    *,
    prefer_engine: str = "auto",
    max_hops: int | None = None,
) -> ConversionRoute | None:
    """Reference string-keyed Bidirectional Dijkstra matching pre-optimization semantics."""
    reg = graph.registry
    src = reg.resolve_alias(src_ext) or canon_ext(src_ext)
    dst = reg.resolve_alias(dst_ext) or canon_ext(dst_ext)
    if not src or not dst:
        return None
    pref = (prefer_engine or "auto").strip().lower()
    hops_limit = graph.max_hops if max_hops is None else max(1, int(max_hops))

    def _eff(
        edge: ConversionEdge,
        src_cat: FormatCategory | None,
        dst_cat: FormatCategory | None,
        bridge_ext: str | None = None,
    ) -> float:
        cost = edge.cost
        if edge.is_wrapper:
            cost += 4.0
        if pref and pref != "auto":
            hid = edge.handler_id.strip().lower()
            if hid != pref and pref not in hid:
                cost += 100.0
        if bridge_ext is not None:
            fmt = reg.get(bridge_ext)
            is_lossless_fmt = bool(fmt.is_lossless) if fmt is not None else False
            if not edge.is_lossless and not is_lossless_fmt:
                cost += 2.5
            if (
                bridge_ext == "txt"
                and src_cat in _RICH_DOC_CATEGORIES
                and dst_cat in _RICH_DOC_CATEGORIES
            ):
                cost += 50.0
        return cost

    def _is_dead(edge: ConversionEdge) -> bool:
        if not graph._dead_ends:
            return False
        hid = edge.handler_id.strip().lower()
        return (edge.src, edge.dst, hid) in graph._dead_ends or (edge.src, edge.dst, "") in graph._dead_ends

    def _is_destructive(
        src_cat: FormatCategory | None,
        bridge_ext: str,
        dst_cat: FormatCategory | None,
    ) -> bool:
        fmt = reg.get(bridge_ext)
        if fmt is not None and (getattr(fmt, "is_dead_end", False) or not getattr(fmt, "is_intermediate", True)):
            return True
        b_cat = fmt.category if fmt is not None else None
        if b_cat == FormatCategory.IMAGE and src_cat != FormatCategory.IMAGE and dst_cat != FormatCategory.IMAGE:
            return True
        if b_cat == FormatCategory.VIDEO and (
            (src_cat == FormatCategory.IMAGE and dst_cat == FormatCategory.AUDIO)
            or (src_cat == FormatCategory.AUDIO and dst_cat == FormatCategory.IMAGE)
        ):
            return True
        return False

    if src == dst:
        self_edges = [e for e in graph._adj.get(src, ()) if e.dst == dst]
        if self_edges:
            best = min(self_edges, key=lambda e: (_eff(e, None, None), e.cost, e.handler_id))
            return ConversionRoute(src=src, dst=dst, edges=(best,), total_cost=round(best.cost, 6))
        if src in reg or src in graph._adj or src in graph._rev_adj:
            copy_edge = ConversionEdge(
                src=src,
                dst=dst,
                handler_id="copy",
                cost=0.1,
                supports_gpu=False,
                is_remux=True,
                is_lossless=True,
            )
            return ConversionRoute(src=src, dst=dst, edges=(copy_edge,), total_cost=0.1)
        return None

    if src not in graph._adj or dst not in graph._rev_adj:
        return None
    if src == "xyz" and dst == "stl" and not any(e.dst == "stl" for e in graph._adj.get("xyz", ())):
        return None

    src_fmt = reg.get(src)
    dst_fmt = reg.get(dst)
    src_cat = src_fmt.category if src_fmt is not None else None
    dst_cat = dst_fmt.category if dst_fmt is not None else None

    seq = 0
    fwd_heap: list[tuple[float, int, float, int, str, tuple[ConversionEdge, ...], frozenset[str]]] = [
        (0.0, 0, 0.0, seq, src, (), frozenset({src}))
    ]
    bwd_heap: list[tuple[float, int, float, int, str, tuple[ConversionEdge, ...], frozenset[str]]] = [
        (0.0, 0, 0.0, seq, dst, (), frozenset({dst}))
    ]
    fwd_best: dict[str, float] = {src: 0.0}
    bwd_best: dict[str, float] = {dst: 0.0}
    fwd_states: dict[str, list[tuple[float, int, float, tuple[ConversionEdge, ...], frozenset[str]]]] = {
        src: [(0.0, 0, 0.0, (), frozenset({src}))]
    }
    bwd_states: dict[str, list[tuple[float, int, float, tuple[ConversionEdge, ...], frozenset[str]]]] = {
        dst: [(0.0, 0, 0.0, (), frozenset({dst}))]
    }

    best_mu = math.inf
    best_key: tuple[float, int, float] | None = None
    best_edges: tuple[ConversionEdge, ...] | None = None
    best_real = 0.0

    def _join(node, f_eff, f_steps, f_real, f_edges, f_vis, b_eff, b_steps, b_real, b_edges_rev, b_vis):
        nonlocal best_mu, best_key, best_edges, best_real
        total_steps = f_steps + b_steps
        if total_steps == 0 or total_steps > hops_limit:
            return
        if not (f_vis - {node}).isdisjoint(b_vis - {node}):
            return
        cand_key = (f_eff + b_eff, total_steps, f_real + b_real)
        if best_key is None or cand_key < best_key:
            best_key = cand_key
            best_mu = f_eff + b_eff
            best_edges = f_edges + tuple(reversed(b_edges_rev))
            best_real = f_real + b_real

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
            for b_eff, b_steps, b_real, b_edges_rev, b_vis in bwd_states.get(u, ()):
                _join(u, f_eff, f_steps, f_real, f_edges, f_vis, b_eff, b_steps, b_real, b_edges_rev, b_vis)
            if f_steps >= hops_limit:
                continue
            for edge in graph._adj.get(u, ()):
                if _is_dead(edge):
                    continue
                v = edge.dst
                if v in f_vis:
                    continue
                is_bridge = v != dst
                if edge.is_wrapper and is_bridge:
                    continue
                if is_bridge and _is_destructive(src_cat, v, dst_cat):
                    continue
                next_eff = f_eff + _eff(edge, src_cat, dst_cat, v if is_bridge else None)
                if next_eff > best_mu + 1e-9:
                    continue
                prev = fwd_best.get(v)
                if prev is None or next_eff <= prev + 1e-9:
                    if prev is None or next_eff < prev:
                        fwd_best[v] = next_eff
                    ns, nr, ne, nv = f_steps + 1, f_real + edge.cost, f_edges + (edge,), f_vis | {v}
                    fwd_states.setdefault(v, []).append((next_eff, ns, nr, ne, nv))
                    for b_eff, b_steps, b_real, b_edges_rev, b_vis in bwd_states.get(v, ()):
                        _join(v, next_eff, ns, nr, ne, nv, b_eff, b_steps, b_real, b_edges_rev, b_vis)
                    seq += 1
                    heapq.heappush(fwd_heap, (next_eff, ns, nr, seq, v, ne, nv))
        else:
            b_eff, b_steps, b_real, _, u, b_edges_rev, b_vis = heapq.heappop(bwd_heap)
            if b_eff > best_mu + 1e-9:
                continue
            for f_eff, f_steps, f_real, f_edges, f_vis in fwd_states.get(u, ()):
                _join(u, f_eff, f_steps, f_real, f_edges, f_vis, b_eff, b_steps, b_real, b_edges_rev, b_vis)
            if b_steps >= hops_limit:
                continue
            for edge in graph._rev_adj.get(u, ()):
                if _is_dead(edge):
                    continue
                v = edge.src
                if v in b_vis:
                    continue
                if edge.is_wrapper and b_steps > 0:
                    continue
                is_bridge = v != src
                if is_bridge and _is_destructive(src_cat, v, dst_cat):
                    continue
                next_eff = b_eff + _eff(edge, src_cat, dst_cat, v if is_bridge else None)
                if next_eff > best_mu + 1e-9:
                    continue
                prev = bwd_best.get(v)
                if prev is None or next_eff <= prev + 1e-9:
                    if prev is None or next_eff < prev:
                        bwd_best[v] = next_eff
                    ns, nr, ne, nv = b_steps + 1, b_real + edge.cost, b_edges_rev + (edge,), b_vis | {v}
                    bwd_states.setdefault(v, []).append((next_eff, ns, nr, ne, nv))
                    for f_eff, f_steps, f_real, f_edges, f_vis in fwd_states.get(v, ()):
                        _join(v, f_eff, f_steps, f_real, f_edges, f_vis, next_eff, ns, nr, ne, nv)
                    seq += 1
                    heapq.heappush(bwd_heap, (next_eff, ns, nr, seq, v, ne, nv))

    if best_edges is None:
        return None
    return ConversionRoute(src=src, dst=dst, edges=best_edges, total_cost=round(best_real, 6))


@pytest.fixture(scope="module")
def default_converter():
    return build_universal_converter()


def test_exact_route_equivalence_aliases_multihop_bridges_and_misses(default_converter):
    graph = default_converter.graph
    cases = [
        # Aliases & casing/dot normalization
        (".JPEG", "png", "auto", None),
        (" jpeg ", ".TIF", "auto", None),
        ("markdown", "htm", "auto", None),
        ("yml", "json", "auto", None),
        ("sqlite3", "csv", "auto", None),
        # Self-routes (known & unknown)
        ("png", "PNG", "auto", None),
        (".jpeg", "jpg", "auto", None),
        ("not_a_format", "not_a_format", "auto", None),
        # Multi-hop & bridge routes
        ("svgz", "png", "auto", None),
        ("svgz", "ico", "auto", None),
        ("json", "xlsx", "auto", None),
        ("md", "pdf", "auto", None),
        ("py", "pdf", "auto", None),
        ("cbr", "pdf", "auto", None),
        # Engine preference & max_hops
        ("png", "webp", "ffmpeg", None),
        ("png", "webp", "image", None),
        ("md", "pdf", "document", 1),
        ("md", "pdf", "document", 3),
        # Wrapper terminal targets
        ("png", "zip", "auto", None),
        ("mp4", "b64", "auto", None),
        ("json", "datauri", "auto", None),
        # Unroutable / destructive bridges / misses
        ("docx", "pdf", "auto", None),
        ("mp4", "docx", "auto", None),
        ("txt", "mp3", "auto", None),
        ("xyz", "stl", "auto", None),
        ("png", "no_such_ext", "auto", None),
        ("", "png", "auto", None),
        ("png", "   ", "auto", None),
    ]

    for src, dst, pref, hops in cases:
        expected = _reference_find_route(graph, src, dst, prefer_engine=pref, max_hops=hops)
        actual = graph.find_route(src, dst, prefer_engine=pref, max_hops=hops)
        assert actual == expected, f"Mismatch for {(src, dst, pref, hops)}: {actual!r} != {expected!r}"


def test_deterministic_tie_breaking_bridge_penalties_and_dead_ends():
    reg = FormatRegistry(
        (
            FileFormat("docx", "application/docx", "DOCX", FormatCategory.DOCUMENT),
            FileFormat("pdf", "application/pdf", "PDF", FormatCategory.DOCUMENT),
            FileFormat("html", "text/html", "HTML", FormatCategory.DOCUMENT, is_lossless=True),
            FileFormat("txt", "text/plain", "TXT", FormatCategory.TEXT, is_lossless=True),
            FileFormat("png", "image/png", "PNG", FormatCategory.IMAGE, is_lossless=True),
            FileFormat("mp4", "video/mp4", "MP4", FormatCategory.VIDEO),
            FileFormat("mp3", "audio/mpeg", "MP3", FormatCategory.AUDIO),
            FileFormat("b64", "text/plain", "Base64", FormatCategory.DATA, is_intermediate=False),
            FileFormat("jpg", "image/jpeg", "JPG", FormatCategory.IMAGE, aliases=("jpeg",)),
            FileFormat("mid_a", "application/octet-stream", "MidA", FormatCategory.DATA, is_lossless=False),
            FileFormat("mid_b", "application/octet-stream", "MidB", FormatCategory.DATA, is_lossless=True),
            FileFormat("dst_x", "application/octet-stream", "DstX", FormatCategory.DATA),
        )
    )
    graph = TraversionGraph(registry=reg, max_hops=4)
    # Build via add_edge() to exercise lazy index rebuild as well as add_edges().
    edges = [
        # Destructive bridges must be blocked.
        ConversionEdge("docx", "png", "doc", cost=0.1),
        ConversionEdge("png", "pdf", "img", cost=0.1),
        ConversionEdge("png", "mp4", "ff", cost=0.1),
        ConversionEdge("mp4", "mp3", "ff", cost=0.1),
        ConversionEdge("png", "b64", "enc", cost=0.1, is_lossless=True),
        ConversionEdge("b64", "jpg", "enc", cost=0.1, is_lossless=True),
        # Rich-doc txt bridge penalty (+50) pushes route through html instead of txt.
        ConversionEdge("docx", "txt", "doc", cost=1.0, is_lossless=True),
        ConversionEdge("txt", "pdf", "doc", cost=1.0, is_lossless=True),
        ConversionEdge("docx", "html", "doc", cost=3.0, is_lossless=True),
        ConversionEdge("html", "pdf", "doc", cost=3.0, is_lossless=True),
        # Lossy bridge penalty (+2.5) prefers lossless intermediate mid_b over mid_a.
        ConversionEdge("jpg", "mid_a", "h1", cost=1.0, is_lossless=False),
        ConversionEdge("mid_a", "dst_x", "h1", cost=1.0, is_lossless=False),
        ConversionEdge("jpg", "mid_b", "h2", cost=1.5, is_lossless=True),
        ConversionEdge("mid_b", "dst_x", "h2", cost=1.5, is_lossless=True),
        # Exact tie between two parallel self-edges resolves deterministically by handler_id.
        ConversionEdge("jpg", "jpg", "z_handler", cost=0.5),
        ConversionEdge("jpg", "jpg", "a_handler", cost=0.5),
        # Wrapper edge cannot be used as intermediate bridge (eff=8.0 > mid_a fwd+bwd eff=7.0 > mid_b eff=3.0).
        ConversionEdge("jpg", "dst_x", "wrap", cost=4.0, is_wrapper=True),
        ConversionEdge("dst_x", "html", "h3", cost=0.2),
        ConversionEdge("jpg", "wrap_only", "wrap", cost=0.1, is_wrapper=True),
        ConversionEdge("wrap_only", "wrap_end", "h3", cost=0.1),
    ]
    for edge in edges:
        graph.add_edge(edge)

    assert graph.find_route("docx", "pdf").hops == ("docx", "html", "pdf")
    assert graph.find_route("png", "mp3") is None
    # Non-intermediate b64 must never be crossed as a bridge.
    assert graph.find_route("png", "jpeg") is None
    # Lossless bridge mid_b (3.0) beats lossy mid_a (1.0 + 2.5 + 1.0 = 4.5).
    assert graph.find_route("jpeg", "dst_x").hops == ("jpg", "mid_b", "dst_x")
    # Self-edge tie-break chooses handler_id="a_handler".
    self_route = graph.find_route("jpeg", "jpg")
    assert self_route is not None and self_route.edges[0].handler_id == "a_handler"
    # Direct wrapper works as terminal hop, never as bridge.
    assert graph.find_route("jpeg", "wrap_only") is not None
    assert graph.find_route("jpeg", "wrap_end") is None
    assert graph.find_route("jpeg", "html").hops == ("jpg", "mid_b", "dst_x", "html")

    # Dead-end hop blocking bypasses mid_b, forcing mid_a, and restores cleanly.
    graph.add_dead_end("jpeg", "mid_b", "h2")
    bypass = graph.find_route("jpeg", "dst_x")
    assert bypass is not None and bypass.hops == ("jpg", "mid_a", "dst_x")
    assert bypass == _reference_find_route(graph, "jpeg", "dst_x")
    graph.clear_dead_ends()
    restored = graph.find_route("jpeg", "dst_x")
    assert restored is not None and restored.hops == ("jpg", "mid_b", "dst_x")


def test_zero_resolve_alias_and_registry_get_calls_during_search(default_converter, monkeypatch):
    graph = default_converter.graph
    reg = default_converter.registry
    graph._invalidate_caches()

    calls = {"resolve_alias": 0, "get": 0}
    orig_resolve = reg.resolve_alias
    orig_get = reg.get

    def _spy_resolve(ext):
        calls["resolve_alias"] += 1
        return orig_resolve(ext)

    def _spy_get(ext):
        calls["get"] += 1
        return orig_get(ext)

    monkeypatch.setattr(reg, "resolve_alias", _spy_resolve)
    monkeypatch.setattr(reg, "get", _spy_get)

    # Cold queries: hits, aliases, multi-hop, wrappers, and heavy misses
    queries = [
        ("png", "webp"),
        (".jpeg", "ico"),
        ("svgz", "png"),
        ("md", "pdf"),
        ("mp4", "docx"),
        ("txt", "mp3"),
        ("wav", "unknown_target"),
        ("json", "stl"),
        ("cbr", "pdf"),
        ("mp4", "mp3"),
    ]
    for src, dst in queries:
        graph.find_route(src, dst)
    # Direct _find_route_impl bypasses lru_cache
    graph._find_route_impl("md", "pdf", "auto", 5)
    # Reachability traversals must also perform zero registry lookups inside the loop
    graph.reachable_targets("svgz", include_wrappers=True)
    graph.reachable_routes("json", include_wrappers=False)

    assert calls["resolve_alias"] == 0, f"Expected 0 resolve_alias calls, got {calls['resolve_alias']}"
    assert calls["get"] == 0, f"Expected 0 registry.get calls, got {calls['get']}"


def test_warm_cache_preserves_hits_and_identical_routes(default_converter):
    graph = default_converter.graph
    graph._invalidate_caches()

    queries = [
        (".jpeg", "png"),
        ("png", "webp"),
        ("svgz", "ico"),
        ("mp4", "docx"),
        ("markdown", "htm"),
        ("json", "xlsx"),
    ]
    cold_routes = [graph.find_route(s, d) for s, d in queries]
    info_after_cold = graph._find_route_cached.cache_info()
    assert info_after_cold.misses == len(queries)

    warm_routes = [graph.find_route(s, d) for s, d in queries]
    info_after_warm = graph._find_route_cached.cache_info()
    assert info_after_warm.hits == info_after_cold.hits + len(queries)
    assert info_after_warm.misses == info_after_cold.misses
    for cold_r, warm_r in zip(cold_routes, warm_routes, strict=True):
        assert cold_r is warm_r


def test_dynamic_registry_register_and_duck_typed_registry():
    reg = FormatRegistry(())
    reg.register(FileFormat("aaa", "app/a", "AAA", FormatCategory.DATA))
    reg.register(FileFormat("bbb", "app/b", "BBB", FormatCategory.IMAGE, is_lossless=True))
    reg.register(FileFormat("ccc", "app/c", "CCC", FormatCategory.DATA))

    graph = TraversionGraph(registry=reg, max_hops=3)
    graph.add_edges(
        [
            ConversionEdge("aaa", "bbb", "h1", cost=1.0),
            ConversionEdge("bbb", "ccc", "h2", cost=1.0),
        ]
    )
    # Initially bbb is IMAGE, so aaa -> bbb -> ccc is blocked as a destructive bridge.
    assert graph.find_route("aaa", "ccc") is None

    # Mutating registry updates _version, triggering automatic index resync & cache invalidation.
    reg.register(FileFormat("bbb", "app/b", "BBB", FormatCategory.DATA, is_lossless=True))
    route = graph.find_route("aaa", "ccc")
    assert route is not None and route.hops == ("aaa", "bbb", "ccc")

    # Registering a new alias also takes effect automatically.
    reg.register(FileFormat("aaa", "app/a", "AAA", FormatCategory.DATA, aliases=("alpha",)))
    alias_route = graph.find_route(".ALPHA", "ccc")
    assert alias_route is not None and alias_route.hops == ("aaa", "bbb", "ccc")

    # Duck-typed registry without _formats / _aliases / _version works via all_formats() fallback.
    class _MinimalRegistry:
        def __init__(self, fmts: tuple[FileFormat, ...]) -> None:
            self._items = fmts

        def all_formats(self) -> tuple[FileFormat, ...]:
            return self._items

        def resolve_alias(self, ext: str | None) -> str:
            raise AssertionError("resolve_alias should not be called during search")

        def get(self, ext: str | None) -> Any:
            raise AssertionError("registry.get should not be called during search")

    minimal = _MinimalRegistry(
        (
            FileFormat("srcfmt", "app/s", "Src", FormatCategory.DATA, aliases=("sf",)),
            FileFormat("dstfmt", "app/d", "Dst", FormatCategory.DATA),
        )
    )
    duck_graph = TraversionGraph(registry=minimal, max_hops=3)  # type: ignore[arg-type]
    duck_graph.add_edges([ConversionEdge("srcfmt", "dstfmt", "duck", cost=1.0)])
    duck_route = duck_graph.find_route("SF", "dstfmt")
    assert duck_route is not None and duck_route.hops == ("srcfmt", "dstfmt")
    assert isinstance(duck_graph._find_route_cached, functools._lru_cache_wrapper)
