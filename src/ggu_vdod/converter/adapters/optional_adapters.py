"""Optional external tool/package adapters discovered safely at runtime."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable

from ...config.paths import get_default_pandoc_path
from ..graph import ConversionEdge, ConversionError, ConversionGraph, normalize_ext


def _default_which(name: str) -> str | None:
    if name == "pandoc":
        return get_default_pandoc_path()
    return shutil.which(name)


def inspect_optional_capabilities(
    *,
    which_fn: Callable[[str], str | None] | None = None,
    find_spec_fn: Callable[[str], Any] | None = None,
) -> dict[str, bool]:
    """Return availability map for optional conversion tools and libraries."""
    which = which_fn or _default_which
    find_spec = find_spec_fn or importlib.util.find_spec

    def _has_cli(name: str) -> bool:
        try:
            return bool(which(name))
        except Exception:
            return False

    def _has_mod(name: str) -> bool:
        try:
            return find_spec(name) is not None
        except Exception:
            return False

    return {
        "pandoc": _has_cli("pandoc"),
        "soffice": _has_cli("soffice") or _has_cli("libreoffice"),
        "vtracer": _has_mod("vtracer") or _has_cli("vtracer"),
        "pypdf": _has_mod("pypdf"),
        "cairosvg": _has_mod("cairosvg"),
        "weasyprint": _has_mod("weasyprint"),
    }


def _run_subprocess(cmd: list[str], error_prefix: str, timeout: float = 180.0) -> None:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(f"{error_prefix}: timed out after {int(timeout)}s") from exc
    if res.returncode != 0:
        detail = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
        raise ConversionError(f"{error_prefix}: {detail}")


def _make_pandoc_handler(pandoc_exe: str) -> Callable[[Path, Path, dict[str, Any]], Path]:
    def _handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        _run_subprocess([pandoc_exe, str(src_path), "-o", str(dst_path)], "Pandoc failed")
        return dst_path

    return _handler


def _make_soffice_handler(soffice_exe: str) -> Callable[[Path, Path, dict[str, Any]], Path]:
    def _handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
        dst_ext = normalize_ext(options.get("_dst_ext") or dst_path.suffix).lower()
        out_dir = dst_path.parent
        out_dir.mkdir(parents=True, exist_ok=True)
        _run_subprocess(
            [soffice_exe, "--headless", "--convert-to", dst_ext, "--outdir", str(out_dir), str(src_path)],
            "LibreOffice failed",
        )
        produced = out_dir / f"{src_path.stem}.{dst_ext}"
        if produced.is_file() and produced != dst_path:
            if dst_path.exists():
                dst_path.unlink()
            produced.replace(dst_path)
        return dst_path

    return _handler


def _vtracer_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import vtracer

        vtracer.convert_image_to_svg_py(str(src_path), str(dst_path))
        return dst_path
    except ImportError as exc:
        exe = shutil.which("vtracer")
        if not exe:
            raise ConversionError("vtracer is not available") from exc
        _run_subprocess([exe, "--input", str(src_path), "--output", str(dst_path)], "vtracer failed")
        return dst_path


def _cairosvg_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    import cairosvg

    dst_ext = normalize_ext(options.get("_dst_ext") or dst_path.suffix)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_ext == "PNG":
        cairosvg.svg2png(url=str(src_path), write_to=str(dst_path))
    elif dst_ext == "PDF":
        cairosvg.svg2pdf(url=str(src_path), write_to=str(dst_path))
    else:
        raise ConversionError(f"Unsupported CairoSVG output format: {dst_ext}")
    return dst_path


def _weasyprint_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    import weasyprint

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    weasyprint.HTML(filename=str(src_path)).write_pdf(str(dst_path))
    return dst_path


def _pypdf_txt_handler(src_path: Path, dst_path: Path, options: dict[str, Any]) -> Path:
    from pypdf import PdfReader

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    reader = PdfReader(str(src_path))
    pages = [(page.extract_text() or "").strip() for page in reader.pages]
    dst_path.write_text("\n\n".join(p for p in pages if p) + "\n", encoding="utf-8")
    return dst_path


def register_optional_edges(
    graph: ConversionGraph,
    *,
    which_fn: Callable[[str], str | None] | None = None,
    find_spec_fn: Callable[[str], Any] | None = None,
) -> dict[str, bool]:
    """Inspect optional backends and register only edges whose runtime exists."""
    which = which_fn or _default_which
    find_spec = find_spec_fn or importlib.util.find_spec
    caps = inspect_optional_capabilities(which_fn=which, find_spec_fn=find_spec)

    if caps["pandoc"]:
        pandoc_exe = which("pandoc") or "pandoc"
        pandoc_handler = _make_pandoc_handler(pandoc_exe)
        for src, dst in (
            ("MD", "DOCX"),
            ("DOCX", "MD"),
            ("MD", "HTML"),
            ("HTML", "MD"),
            ("HTML", "DOCX"),
            ("DOCX", "HTML"),
            ("TXT", "DOCX"),
            ("DOCX", "TXT"),
        ):
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=0.8 if dst == "DOCX" or src == "DOCX" else 1.1,
                    engine="Pandoc",
                    handler=pandoc_handler,
                    is_lossless=False,
                )
            )

    if caps["soffice"]:
        soffice_exe = which("soffice") or which("libreoffice") or "soffice"
        soffice_handler = _make_soffice_handler(soffice_exe)
        for src, dst in (
            ("DOCX", "PDF"),
            ("DOCX", "HTML"),
            ("DOCX", "TXT"),
            ("HTML", "PDF"),
            ("TXT", "PDF"),
        ):
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext=dst,
                    cost=1.2,
                    engine="LibreOffice",
                    handler=soffice_handler,
                    is_lossless=False,
                )
            )

    if caps["vtracer"]:
        for src in ("PNG", "JPG", "WEBP", "BMP"):
            graph.add_edge(
                ConversionEdge(
                    src_ext=src,
                    dst_ext="SVG",
                    cost=1.5,
                    engine="vtracer",
                    handler=_vtracer_handler,
                    is_lossless=False,
                )
            )

    if caps["cairosvg"]:
        for dst in ("PNG", "PDF"):
            graph.add_edge(
                ConversionEdge(
                    src_ext="SVG",
                    dst_ext=dst,
                    cost=1.0,
                    engine="CairoSVG",
                    handler=_cairosvg_handler,
                    is_lossless=False,
                )
            )

    if caps["weasyprint"]:
        graph.add_edge(
            ConversionEdge(
                src_ext="HTML",
                dst_ext="PDF",
                cost=1.1,
                engine="WeasyPrint",
                handler=_weasyprint_handler,
                is_lossless=False,
            )
        )

    if caps["pypdf"]:
        graph.add_edge(
            ConversionEdge(
                src_ext="PDF",
                dst_ext="TXT",
                cost=1.2,
                engine="pypdf",
                handler=_pypdf_txt_handler,
                is_lossless=False,
            )
        )

    return caps


__all__ = ["inspect_optional_capabilities", "register_optional_edges"]
