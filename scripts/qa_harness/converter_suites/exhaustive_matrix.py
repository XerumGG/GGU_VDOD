"""Stage 2: Exhaustive converter QA matrix suites (Pass A, Pass B, Pass C, and Cartesian)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from ..core import ensure_src_on_path
from ..probes import locate_ffprobe, verify_converted_output
from . import (
    CATEGORY_SUITE_MAP,
    BaseConverterQASuite,
    ConverterQACase,
    ConverterQACaseResult,
    ConverterQAContext,
    make_converter_fail_result,
    register_converter_suite,
)

ensure_src_on_path()

from ggu_vdod.config.paths import get_default_ffmpeg_path
from ggu_vdod.converter.engine import UniversalConverter, build_universal_converter
from ggu_vdod.converter.handlers.base import has_module, which_binary
from ggu_vdod.converter.models import FormatCategory
from ggu_vdod.converter.registry import get_default_registry

# Canonical golden seed candidates per category (in preference order)
CANONICAL_SEEDS: dict[FormatCategory, tuple[str, ...]] = {
    FormatCategory.IMAGE: ("png", "jpg", "webp"),
    FormatCategory.VECTOR: ("svg", "svgz"),
    FormatCategory.VIDEO: ("mp4", "mkv", "mov"),
    FormatCategory.AUDIO: ("wav", "mp3", "flac"),
    FormatCategory.DOCUMENT: ("md", "docx", "html", "txt"),
    FormatCategory.SPREADSHEET: ("xlsx", "csv", "ods"),
    FormatCategory.PRESENTATION: ("pptx", "odp"),
    FormatCategory.ARCHIVE: ("zip", "tar"),
    FormatCategory.DATA: ("json", "csv", "yaml"),
    FormatCategory.FONT: ("ttf", "otf", "woff"),
    FormatCategory.MODEL_3D: ("obj", "stl", "ply"),
    FormatCategory.DATABASE: ("sqlite", "db", "itdb"),
    FormatCategory.TEXT: ("txt", "srt", "vtt"),
    FormatCategory.CODE: ("py", "js", "ts"),
}

# Pass B canonical hubs per category
CATEGORY_HUBS: dict[FormatCategory, tuple[str, ...]] = {
    FormatCategory.IMAGE: ("png",),
    FormatCategory.VECTOR: ("png", "pdf"),
    FormatCategory.VIDEO: ("mp4",),
    FormatCategory.AUDIO: ("wav",),
    FormatCategory.DOCUMENT: ("pdf", "txt"),
    FormatCategory.SPREADSHEET: ("csv", "xlsx"),
    FormatCategory.PRESENTATION: ("pdf",),
    FormatCategory.ARCHIVE: ("zip",),
    FormatCategory.DATA: ("json",),
    FormatCategory.FONT: ("ttf", "woff2"),
    FormatCategory.MODEL_3D: ("obj", "stl"),
    FormatCategory.DATABASE: ("csv", "json"),
    FormatCategory.TEXT: ("html", "pdf"),
    FormatCategory.CODE: ("html", "txt"),
}

# Pass C cross-category bridges mapped to source category
CROSS_CATEGORY_BRIDGES: dict[FormatCategory, tuple[tuple[str, ...], tuple[str, ...]]] = {
    FormatCategory.VIDEO: (("mp4", "mkv"), ("mp3", "wav", "gif")),
    FormatCategory.IMAGE: (("png", "jpg"), ("pdf",)),
    FormatCategory.DOCUMENT: (("md", "docx", "txt"), ("html", "md")),
    FormatCategory.SPREADSHEET: (("xlsx", "ods", "csv"), ("json",)),
    FormatCategory.DATABASE: (("sqlite", "db"), ("xlsx",)),
}

_THREAD_LOCAL = threading.local()


def _get_thread_converter() -> UniversalConverter:
    """Return a thread-isolated UniversalConverter so timeouts/cancellations never kill sibling workers."""
    conv = getattr(_THREAD_LOCAL, "converter", None)
    if conv is None:
        conv = build_universal_converter()
        _THREAD_LOCAL.converter = conv
    return conv


def _resolve_ffmpeg_path(ctx: ConverterQAContext) -> str:
    custom = str(ctx.extra.get("ffmpeg_path") or "").strip()
    if custom:
        return custom
    return str(get_default_ffmpeg_path() or "")


def _classify_missing_tool(src_ext: str, dst_ext: str) -> str | None:
    """Return exact missing binary/package name if *(src_ext, dst_ext)* only lacks an optional tool."""
    pair = {src_ext, dst_ext}

    # FFmpeg
    ffmpeg_exe = get_default_ffmpeg_path() or which_binary("ffmpeg")
    if not ffmpeg_exe:
        reg = get_default_registry()
        s_cat = reg.category_of(src_ext)
        d_cat = reg.category_of(dst_ext)
        if s_cat in {FormatCategory.VIDEO, FormatCategory.AUDIO} or d_cat in {FormatCategory.VIDEO, FormatCategory.AUDIO}:
            return "ffmpeg"

    # FontTools / brotli
    if "woff2" in pair and not (has_module("fontTools") and (has_module("brotli") or has_module("brotlicffi"))):
        missing = []
        if not has_module("fontTools"):
            missing.append("fontTools")
        if not (has_module("brotli") or has_module("brotlicffi")):
            missing.append("brotli")
        return "+".join(missing)
    if src_ext == "ttc" and not has_module("fontTools"):
        return "fontTools"

    # 3D optional backends
    if "fbx" in pair and not which_binary("assimp"):
        return "assimp"
    if (pair & {"3mf", "dae"}) and not has_module("trimesh") and not which_binary("assimp"):
        return "trimesh"

    # Parquet
    if "parquet" in pair and not has_module("pyarrow"):
        return "pyarrow"

    # 7-Zip
    sevenzip_read_only = {"rar", "cbr", "iso", "cab", "arj", "lzh", "zst", "tzst"}
    sevenzip_writable = {"7z", "cb7"}
    if (src_ext in (sevenzip_read_only | sevenzip_writable) or dst_ext in sevenzip_writable) and not (
        which_binary("7zz") or which_binary("7z")
    ):
        return "7z"

    # LibreOffice (soffice)
    soffice = which_binary("soffice") or which_binary("libreoffice")
    if not soffice:
        if src_ext in {"doc", "xls", "ppt"}:
            return "soffice"
        if src_ext in {"xlsx", "ods"} and dst_ext == "pdf":
            return "soffice"
        if src_ext in {"docm", "dotx", "fodt", "xlsm", "xltx", "xltm", "ots", "fods", "pptm", "potx", "potm", "ppsx", "pps", "otp", "fodp"}:
            return "soffice"

    # Typst
    if src_ext == "typ" and dst_ext in {"pdf", "png", "svg"} and not which_binary("typst"):
        return "typst"

    # PyMuPDF (fitz)
    if src_ext in {"xps", "oxps", "mobi", "fb2", "hwpx", "pclm"} and not has_module("fitz"):
        return "fitz"

    # Pandoc extra markup targets
    pandoc_only_targets = {"rst", "adoc", "asciidoc", "tex", "latex", "org", "typ", "man", "textile", "mediawiki"}
    if dst_ext in pandoc_only_targets and not which_binary("pandoc"):
        return "pandoc"
    if src_ext in {"asciidoc", "latex", "mediawiki", "textile", "man"} and not which_binary("pandoc"):
        return "pandoc"

    # Vector CLI formats (EPS/PS/EMF/WMF/AI/ODG)
    if (
        src_ext in {"eps", "ps", "emf", "wmf", "ai", "odg"}
        and dst_ext in {"svg", "pdf", "png"}
        and not (which_binary("inkscape") or which_binary("magick") or soffice)
    ):
        return "inkscape"

    # ImageMagick / HEIF / JXL
    magick = which_binary("magick")
    if pair & {"heic", "heif"} and not has_module("pillow_heif") and not magick:
        return "magick"
    if "jxl" in pair and not has_module("pillow_jxl") and not magick:
        return "magick"

    magick_read_only = {
        "xcf", "kra", "ora", "raw", "cr2", "cr3", "nef", "arw", "dng", "orf",
        "rw2", "raf", "pef", "srw", "mrw", "erf", "kdc", "dcr",
    }
    magick_rw = {
        "exr", "hdr", "dpx", "cin", "fits", "pam", "pfm", "ras", "xpm",
        "wbmp", "jpf", "jpx", "jxr", "flif", "bpg", "mng", "jng",
        "psd", "ps", "eps",
    }
    if not magick:
        reg = get_default_registry()
        if (src_ext in (magick_read_only | magick_rw) or dst_ext in magick_rw) and (
            reg.category_of(src_ext) == FormatCategory.IMAGE or reg.category_of(dst_ext) == FormatCategory.IMAGE
        ):
            return "magick"

    return None


def _detect_missing_tool_from_error(exc: BaseException) -> str | None:
    msg = str(exc).lower()
    checks = (
        ("ffmpeg binary not found", "ffmpeg"),
        ("ffprobe", "ffprobe"),
        ("libreoffice (soffice)", "soffice"),
        ("soffice", "soffice"),
        ("assimp cli is not available", "assimp"),
        ("7-zip binary not available", "7z"),
        ("fonttools is required", "fontTools"),
        ("no svg renderer available", "resvg/inkscape"),
        ("imagemagick", "magick"),
        ("pandoc", "pandoc"),
        ("typst", "typst"),
    )
    for needle, tool_name in checks:
        if needle in msg:
            return tool_name
    return None


def _pick_seed_ext(ctx: ConverterQAContext, category: FormatCategory) -> str:
    candidates = CANONICAL_SEEDS.get(category, ())
    for cand in candidates:
        if ctx.fixture_entry(cand) is not None:
            return cand
    # Fall back to any available fixture in category, else first candidate
    reg = get_default_registry()
    for fmt in reg.by_category(category):
        if ctx.fixture_entry(fmt.ext) is not None:
            return fmt.ext
    return candidates[0] if candidates else reg.by_category(category)[0].ext


def _run_conversion_case(
    ctx: ConverterQAContext,
    *,
    case_id: str,
    suite: str,
    category: str,
    pass_kind: str,
    src_ext: str,
    dst_ext: str,
) -> ConverterQACaseResult:
    started = time.monotonic()
    entry = ctx.fixture_entry(src_ext)
    if entry is None:
        return ConverterQACaseResult(
            case_id=case_id,
            suite=suite,
            category=category,
            pass_kind=pass_kind,
            src_ext=src_ext,
            dst_ext=dst_ext,
            status="NO_FIXTURE",
            elapsed_sec=round(time.monotonic() - started, 3),
            fixture_source="missing",
            error=f"No fixture available for .{src_ext}",
        )

    src_path = Path(entry["path"])
    fixture_source = str(entry.get("fixture_source") or "unknown")

    conv = _get_thread_converter()
    route = conv.find_route(src_ext, dst_ext)
    if route is None or not route.edges:
        missing = _classify_missing_tool(src_ext, dst_ext)
        if missing:
            return ConverterQACaseResult(
                case_id=case_id,
                suite=suite,
                category=category,
                pass_kind=pass_kind,
                src_ext=src_ext,
                dst_ext=dst_ext,
                status="SKIP_MISSING_TOOL",
                elapsed_sec=round(time.monotonic() - started, 3),
                fixture_source=fixture_source,
                missing_tool=missing,
                error=f"Missing required tool/library: {missing}",
            )
        return ConverterQACaseResult(
            case_id=case_id,
            suite=suite,
            category=category,
            pass_kind=pass_kind,
            src_ext=src_ext,
            dst_ext=dst_ext,
            status="SKIP_UNSUPPORTED",
            elapsed_sec=round(time.monotonic() - started, 3),
            fixture_source=fixture_source,
            error=f"No conversion route registered for {src_ext} -> {dst_ext}",
        )

    route_label = conv.describe_route(route)
    engines = list(route.engines)
    case_dir = ctx.case_dir(case_id)
    dst_path = case_dir / f"out_{src_ext}_to_{dst_ext}.{dst_ext}"

    ffmpeg_path = _resolve_ffmpeg_path(ctx)
    ffprobe_exe = locate_ffprobe(ffmpeg_path) or ""

    cancel_event = threading.Event()
    timed_out = threading.Event()

    def _on_timeout() -> None:
        timed_out.set()
        cancel_event.set()
        try:
            conv.pipeline.terminate_active_processes()
        except (OSError, RuntimeError) as exc:
            logs.append(f"[timeout] terminate_active_processes error: {exc}")

    timer = threading.Timer(float(ctx.timeout), _on_timeout)
    timer.daemon = True
    logs: list[str] = []

    try:
        timer.start()
        out_path = conv.execute(
            src_path,
            dst_path,
            src_ext=src_ext,
            dst_ext=dst_ext,
            route=route,
            accelerator="auto",
            options={"ffmpeg_path": ffmpeg_path} if ffmpeg_path else {},
            cancel_event=cancel_event,
            log_cb=logs.append,
        )
    except Exception as exc:  # noqa: BLE001
        if timed_out.is_set():
            return make_converter_fail_result(
                case_id,
                suite,
                category,
                pass_kind,
                src_ext,
                dst_ext,
                f"Conversion timed out after {ctx.timeout:.1f}s ({route_label})",
                elapsed_sec=round(time.monotonic() - started, 3),
                route_label=route_label,
                engines=engines,
                fixture_source=fixture_source,
                details={"source_path": str(src_path), "output_path": str(dst_path), "logs": logs[-15:]},
            )
        missing_runtime = _detect_missing_tool_from_error(exc)
        if missing_runtime:
            return ConverterQACaseResult(
                case_id=case_id,
                suite=suite,
                category=category,
                pass_kind=pass_kind,
                src_ext=src_ext,
                dst_ext=dst_ext,
                status="SKIP_MISSING_TOOL",
                elapsed_sec=round(time.monotonic() - started, 3),
                route_label=route_label,
                engines=engines,
                fixture_source=fixture_source,
                missing_tool=missing_runtime,
                error=str(exc),
                details={"source_path": str(src_path), "logs": logs[-15:]},
            )
        return make_converter_fail_result(
            case_id,
            suite,
            category,
            pass_kind,
            src_ext,
            dst_ext,
            exc,
            elapsed_sec=round(time.monotonic() - started, 3),
            route_label=route_label,
            engines=engines,
            fixture_source=fixture_source,
            details={"source_path": str(src_path), "output_path": str(dst_path), "logs": logs[-15:]},
        )
    finally:
        timer.cancel()

    verification = verify_converted_output(out_path, dst_ext, ffprobe_path=ffprobe_exe)
    elapsed = round(time.monotonic() - started, 3)

    if not verification.ok:
        return make_converter_fail_result(
            case_id,
            suite,
            category,
            pass_kind,
            src_ext,
            dst_ext,
            verification.error or "Deep output verification failed",
            elapsed_sec=elapsed,
            route_label=route_label,
            engines=engines,
            fixture_source=fixture_source,
            verifier=verification.verifier,
            details={
                "source_path": str(src_path),
                "output_path": str(out_path),
                "size_bytes": verification.size_bytes,
                "logs": logs[-15:],
            },
        )

    return ConverterQACaseResult(
        case_id=case_id,
        suite=suite,
        category=category,
        pass_kind=pass_kind,
        src_ext=src_ext,
        dst_ext=dst_ext,
        status="PASS",
        elapsed_sec=elapsed,
        size_bytes=verification.size_bytes,
        route_label=route_label,
        engines=engines,
        fixture_source=fixture_source,
        verifier=verification.verifier,
        summary=verification.summary,
        details={
            "source_path": str(src_path),
            "output_path": str(out_path),
            "logs": logs[-10:],
            **verification.details,
        },
    )


class CategoryMatrixSuite(BaseConverterQASuite):
    """Dynamic Pass A / Pass B / Pass C / Cartesian suite for one FormatCategory."""

    category: FormatCategory

    def get_cases(self, ctx: ConverterQAContext) -> list[ConverterQACase]:
        reg = get_default_registry()
        cat = self.category
        cat_name = cat.value
        cat_exts = [f.ext for f in reg.by_category(cat)]

        if ctx.strategy == "cartesian":
            conv = _get_thread_converter()
            runnable: list[ConverterQACase] = []
            unrunnable: list[ConverterQACase] = []
            for src_ext in cat_exts:
                has_fix = ctx.fixture_entry(src_ext) is not None
                reachable = conv.reachable_targets(src_ext) if has_fix else frozenset()
                for dst_ext in cat_exts:
                    if src_ext == dst_ext:
                        continue
                    has_route = dst_ext in reachable
                    cid = f"cartesian_{self.name}_{src_ext}_to_{dst_ext}"
                    case = ConverterQACase(
                        case_id=cid,
                        category=cat_name,
                        pass_kind="cartesian",
                        src_ext=src_ext,
                        dst_ext=dst_ext,
                        fn=lambda c, _cid=cid, _s=src_ext, _d=dst_ext: _run_conversion_case(
                            c,
                            case_id=_cid,
                            suite=self.name,
                            category=cat_name,
                            pass_kind="cartesian",
                            src_ext=_s,
                            dst_ext=_d,
                        ),
                        description=f"Cartesian {src_ext} -> {dst_ext}",
                        has_fixture=has_fix,
                        has_route=has_route,
                    )
                    if has_fix and has_route:
                        runnable.append(case)
                    else:
                        unrunnable.append(case)
            return runnable + unrunnable

        cases: list[ConverterQACase] = []
        seen_pairs: set[tuple[str, str, str]] = set()

        # Pass A (100% Output Encoders): canonical golden seed -> every advertised format in category
        seed_ext = _pick_seed_ext(ctx, cat)
        for dst_ext in cat_exts:
            if dst_ext == seed_ext:
                continue
            key = ("pass_a_encoder", seed_ext, dst_ext)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            cid = f"pass_a_{self.name}_{seed_ext}_to_{dst_ext}"
            cases.append(
                ConverterQACase(
                    case_id=cid,
                    category=cat_name,
                    pass_kind="pass_a_encoder",
                    src_ext=seed_ext,
                    dst_ext=dst_ext,
                    fn=lambda c, _cid=cid, _s=seed_ext, _d=dst_ext: _run_conversion_case(
                        c,
                        case_id=_cid,
                        suite=self.name,
                        category=cat_name,
                        pass_kind="pass_a_encoder",
                        src_ext=_s,
                        dst_ext=_d,
                    ),
                    description=f"Pass A encoder: {seed_ext} -> {dst_ext}",
                )
            )

        # Pass B (100% Input Decoders): every format in category -> category's canonical hub(s)
        hubs = CATEGORY_HUBS.get(cat, ())
        for src_ext in cat_exts:
            for hub_ext in hubs:
                if src_ext == hub_ext:
                    continue
                key = ("pass_b_decoder", src_ext, hub_ext)
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                cid = f"pass_b_{self.name}_{src_ext}_to_{hub_ext}"
                cases.append(
                    ConverterQACase(
                        case_id=cid,
                        category=cat_name,
                        pass_kind="pass_b_decoder",
                        src_ext=src_ext,
                        dst_ext=hub_ext,
                        fn=lambda c, _cid=cid, _s=src_ext, _d=hub_ext: _run_conversion_case(
                            c,
                            case_id=_cid,
                            suite=self.name,
                            category=cat_name,
                            pass_kind="pass_b_decoder",
                            src_ext=_s,
                            dst_ext=_d,
                        ),
                        description=f"Pass B decoder: {src_ext} -> {hub_ext}",
                    )
                )

        # Pass C (Cross-Category Bridges)
        bridge_spec = CROSS_CATEGORY_BRIDGES.get(cat)
        if bridge_spec is not None:
            src_cands, dst_targets = bridge_spec
            bridge_src = next((c for c in src_cands if ctx.fixture_entry(c) is not None), src_cands[0])
            for dst_ext in dst_targets:
                key = ("pass_c_bridge", bridge_src, dst_ext)
                if key in seen_pairs:
                    continue
                seen_pairs.add(key)
                cid = f"pass_c_{self.name}_{bridge_src}_to_{dst_ext}"
                cases.append(
                    ConverterQACase(
                        case_id=cid,
                        category=cat_name,
                        pass_kind="pass_c_bridge",
                        src_ext=bridge_src,
                        dst_ext=dst_ext,
                        fn=lambda c, _cid=cid, _s=bridge_src, _d=dst_ext: _run_conversion_case(
                            c,
                            case_id=_cid,
                            suite=self.name,
                            category=cat_name,
                            pass_kind="pass_c_bridge",
                            src_ext=_s,
                            dst_ext=_d,
                        ),
                        description=f"Pass C bridge: {bridge_src} -> {dst_ext}",
                    )
                )

        return cases


def _register_all_category_suites() -> None:
    for idx, cat in enumerate(FormatCategory, start=1):
        suite_name, folder_name = CATEGORY_SUITE_MAP[cat]
        hubs = ", ".join(CATEGORY_HUBS.get(cat, ()))
        cls = type(
            f"ConverterMatrixSuite_{suite_name}",
            (CategoryMatrixSuite,),
            {"category": cat},
        )
        register_converter_suite(
            suite_name,
            f"{cat.value} ({folder_name}) exhaustive Pass A/B/C matrix (hubs: {hubs}).",
            order=20 + idx,
        )(cls)


_register_all_category_suites()

__all__ = [
    "CANONICAL_SEEDS",
    "CATEGORY_HUBS",
    "CROSS_CATEGORY_BRIDGES",
    "CategoryMatrixSuite",
]
