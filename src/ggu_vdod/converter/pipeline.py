"""Multi-hop temporary-sandbox conversion pipeline with bounded ThreadPoolExecutor & GPU semaphore."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from typing import Any, Callable, Mapping

from .graph import TraversionGraph, os_samefile_safe
from .models import (
    ConversionCancelledError,
    ConversionContext,
    ConversionEdge,
    ConversionError,
    ConversionRoute,
)
from .registry import FormatRegistry, canon_ext, get_default_registry, sniff_format

_DEFAULT_GPU_SEMAPHORE = threading.Semaphore(1)


class _DefaultPipelineCachePolicy:
    @staticmethod
    def get_temp_dir(prefix: str = "ggu_") -> Path:
        from ..config.paths import get_config_dir

        d = Path(get_config_dir()) / "cache" / "tmp"
        d.mkdir(parents=True, exist_ok=True)
        return d


try:
    from ..core.cache_policy import get_cache_policy
except ImportError:
    def get_cache_policy():  # type: ignore[misc]
        try:
            from ..core.cache_policy import get_cache_policy as _real_get_cache_policy

            return _real_get_cache_policy()
        except ImportError:
            return _DefaultPipelineCachePolicy()


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    """Best-effort clean termination of a child subprocess."""
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1.5)
    except Exception:
        pass


class ConversionPipeline:
    """Executes single-hop and multi-hop ConversionRoutes inside isolated temp sandboxes."""

    def __init__(
        self,
        graph: TraversionGraph | None = None,
        handlers: Mapping[str, Any] | Callable[[str], Any] | None = None,
        *,
        max_workers: int = 2,
        registry: FormatRegistry | None = None,
        gpu_semaphore: threading.Semaphore | None = None,
    ) -> None:
        self._registry = registry or get_default_registry()
        self._graph = graph or TraversionGraph(registry=self._registry)
        self._handlers: dict[str, Any] = dict(handlers) if isinstance(handlers, Mapping) else {}
        self._handler_resolver: Callable[[str], Any] | None = handlers if callable(handlers) else None
        self._max_workers = max(1, min(4, int(max_workers)))
        self._executor: ThreadPoolExecutor | None = None
        self._exec_lock = threading.Lock()
        self._gpu_semaphore = gpu_semaphore or _DEFAULT_GPU_SEMAPHORE
        self._proc_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[Any]] = set()

    def register_handler(self, handler_id: str, handler: Any) -> None:
        self._handlers[str(handler_id)] = handler

    def _resolve_handler(self, handler_id: str) -> Any:
        if handler_id in self._handlers:
            return self._handlers[handler_id]
        if self._handler_resolver is not None:
            resolved = self._handler_resolver(handler_id)
            if resolved is not None:
                return resolved
        raise ConversionError(f"No handler registered for id={handler_id!r}")

    def register_process(self, proc: subprocess.Popen[Any]) -> None:
        with self._proc_lock:
            self._active_procs.add(proc)

    def unregister_process(self, proc: subprocess.Popen[Any]) -> None:
        with self._proc_lock:
            self._active_procs.discard(proc)

    def terminate_active_processes(self) -> None:
        with self._proc_lock:
            procs = list(self._active_procs)
        for proc in procs:
            _terminate_process(proc)

    def _get_executor(self) -> ThreadPoolExecutor:
        with self._exec_lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="ggu_conv_pipe",
                )
            return self._executor

    def submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future[Any]:
        """Submit a conversion task to the bounded ThreadPoolExecutor."""
        return self._get_executor().submit(fn, *args, **kwargs)

    def shutdown(self, wait: bool = True) -> None:
        self.terminate_active_processes()
        with self._exec_lock:
            if self._executor is not None:
                self._executor.shutdown(wait=wait)
                self._executor = None

    def _check_pause_and_cancel(
        self,
        pause_event: threading.Event | None,
        cancel_event: threading.Event | None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            self.terminate_active_processes()
            raise ConversionCancelledError("Conversion cancelled")
        while pause_event is not None and pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                self.terminate_active_processes()
                raise ConversionCancelledError("Conversion cancelled")
            threading.Event().wait(0.1)
        if cancel_event is not None and cancel_event.is_set():
            self.terminate_active_processes()
            raise ConversionCancelledError("Conversion cancelled")

    def _run_hop(
        self,
        edge: ConversionEdge,
        ctx: ConversionContext,
    ) -> Path:
        if edge.handler_id == "copy":
            ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ctx.src_path, ctx.dst_path)
            return ctx.dst_path

        handler = self._resolve_handler(edge.handler_id)
        use_gpu_lock = bool(edge.supports_gpu and (ctx.accelerator or "auto").strip().lower() != "cpu")

        if use_gpu_lock:
            with self._gpu_semaphore:
                self._check_pause_and_cancel(None, ctx.cancel_event)
                result = handler.convert(ctx) if hasattr(handler, "convert") else handler(ctx)
        else:
            result = handler.convert(ctx) if hasattr(handler, "convert") else handler(ctx)

        out_path = Path(result) if result is not None else ctx.dst_path
        if not out_path.is_file():
            raise ConversionError(
                f"Handler {edge.handler_id!r} did not produce output file: {out_path}"
            )
        return out_path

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
        """Execute a single-hop or multi-hop conversion inside an isolated temp sandbox."""
        src = Path(src_path)
        dst = Path(dst_path)
        opts = dict(options or {})

        if not src.is_file():
            raise ConversionError(f"Source file does not exist: {src}")

        self._check_pause_and_cancel(pause_event, cancel_event)

        resolved_src = canon_ext(src_ext or opts.get("src_ext") or "")
        if not resolved_src:
            resolved_src = sniff_format(src, registry=self._registry)
        resolved_src = self._registry.resolve_alias(resolved_src) or resolved_src

        resolved_dst = canon_ext(dst_ext or opts.get("dst_ext") or self._registry.resolve_path_ext(dst))
        resolved_dst = self._registry.resolve_alias(resolved_dst) or resolved_dst

        if not resolved_src or not resolved_dst:
            raise ConversionError(
                f"Unable to resolve source/target extension ({resolved_src!r} -> {resolved_dst!r})"
            )

        active_route = route or self._graph.find_route(
            resolved_src,
            resolved_dst,
            prefer_engine=prefer_engine,
        )
        if active_route is None or not active_route.edges:
            raise ConversionError(f"No conversion route available from {resolved_src} to {resolved_dst}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        if log_cb is not None:
            log_cb(
                f"[Pipeline] Route {' -> '.join(active_route.hops)} "
                f"({active_route.steps} step{'s' if active_route.steps != 1 else ''}, "
                f"handlers: {', '.join(active_route.engines)})"
            )

        temp_root = Path(get_cache_policy().get_temp_dir("ggu_conv_"))
        temp_root.mkdir(parents=True, exist_ok=True)
        tmp_ctx = tempfile.TemporaryDirectory(prefix="ggu_conv_", dir=str(temp_root))
        try:
            sandbox_dir = Path(tmp_ctx.name)
            current_input = src
            total_steps = len(active_route.edges)

            for idx, edge in enumerate(active_route.edges):
                self._check_pause_and_cancel(pause_event, cancel_event)
                is_last = idx == total_steps - 1
                step_target = (
                    sandbox_dir / f"step_{idx + 1}_final.{edge.dst.lower()}"
                    if is_last
                    else sandbox_dir / f"step_{idx + 1}.{edge.dst.lower()}"
                )

                def _step_progress(
                    frac: float,
                    detail: str = "",
                    _idx: int = idx,
                    _edge: Any = edge,
                ) -> None:
                    if progress_cb is None:
                        return
                    raw_val = float(frac)
                    if raw_val > 1.0:
                        raw_val /= 100.0
                    clamped = max(0.0, min(1.0, raw_val))
                    overall = ((_idx + clamped) / total_steps) * 100.0
                    label = detail or f"{_edge.handler_id}: {_edge.src} -> {_edge.dst}"
                    progress_cb(overall, label)

                if progress_cb is not None:
                    _step_progress(0.0, f"{edge.handler_id}: {edge.src} -> {edge.dst}")
                if log_cb is not None:
                    log_cb(f"[Step {idx + 1}/{total_steps}] {edge.src} -> {edge.dst} via {edge.handler_id}")

                step_opts = dict(opts)
                step_opts["_register_process"] = self.register_process
                step_opts["_unregister_process"] = self.unregister_process
                step_opts["_pause_event"] = pause_event
                step_opts["_log_cb"] = log_cb
                step_opts["_step_index"] = idx
                step_opts["_total_steps"] = total_steps

                ctx = ConversionContext(
                    src_path=current_input,
                    dst_path=step_target,
                    src_ext=edge.src,
                    dst_ext=edge.dst,
                    sandbox_dir=sandbox_dir,
                    accelerator=accelerator,
                    cancel_event=cancel_event,
                    progress_cb=_step_progress,
                    options=step_opts,
                )

                produced = self._run_hop(edge, ctx)
                self._check_pause_and_cancel(pause_event, cancel_event)
                current_input = produced

                if progress_cb is not None:
                    _step_progress(1.0, f"{edge.handler_id}: {edge.src} -> {edge.dst}")

            # Preserve handler-repacked archive extension (e.g. multi-table SQLite -> CSV ZIP)
            final_dst = dst
            if (
                current_input.suffix
                and dst.suffix
                and current_input.suffix.lower() != dst.suffix.lower()
                and current_input.suffix.lower() == ".zip"
            ):
                final_dst = dst.with_suffix(".zip")

            if os_samefile_safe(src, final_dst):
                raise ConversionError(f"Refusing to overwrite source file: {final_dst}")

            if final_dst.exists():
                final_dst.unlink()
            try:
                shutil.move(str(current_input), str(final_dst))
            except OSError:
                shutil.copy2(current_input, final_dst)

            if not final_dst.is_file():
                raise ConversionError(f"Failed to materialize output file: {final_dst}")

            if log_cb is not None:
                log_cb(f"[Done] Saved {final_dst}")
            return final_dst
        finally:
            try:
                tmp_ctx.cleanup()
            except OSError:
                shutil.rmtree(tmp_ctx.name, ignore_errors=True)


__all__ = [
    "ConversionPipeline",
]
