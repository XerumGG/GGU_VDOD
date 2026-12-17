"""Archive conversion handler: stdlib (zip/tar/gz/bz2/xz/lzma), universal file wrapping, 7-Zip/7zz, comic-book renames, and Zip-Slip guard."""

from __future__ import annotations

import bz2
import gzip
import lzma
from pathlib import Path
import shutil
import stat
import tarfile
from typing import Any
import zipfile

from .base import (
    BaseFormatHandler,
    ConversionContext,
    ConversionEdge,
    FormatCategory,
    SecurityError,
    check_cancelled,
    normalize_ext,
    registry_exts,
    report_progress,
    run_cancellable_cli,
    which_binary,
)

_STDLIB_ARCHIVE_FORMATS: tuple[str, ...] = ("zip", "tar", "gz", "tgz", "bz2", "tbz2", "xz", "txz", "lzma")
_STDLIB_CONTAINER_FORMATS: frozenset[str] = frozenset({"zip", "tar", "tgz", "tbz2", "txz"})
_ZIP_COMPAT_PACKAGES: tuple[str, ...] = ("jar", "apk", "whl", "xpi", "ipa")
_WRAP_ARCHIVE_TARGETS: tuple[str, ...] = ("zip", "tar", "tgz", "tbz2", "txz", "gz", "bz2", "xz", "lzma")
_COMIC_PAIRS: tuple[tuple[str, str], ...] = (
    ("cbz", "zip"),
    ("cbr", "rar"),
    ("cbt", "tar"),
    ("cb7", "7z"),
)

_SEVENZIP_EXCLUDED: frozenset[str] = frozenset({"pe", "elf"})
_SEVENZIP_READ_FORMATS: frozenset[str] = frozenset(
    {"7z", "rar", "zip", "tar", "gz", "tgz", "bz2", "tbz2", "xz", "txz", "iso", "cab", "arj", "lzh", "wim", "zst"}
)
_SEVENZIP_WRITE_FORMATS: frozenset[str] = frozenset({"7z", "zip", "tar", "gz", "bz2", "xz"})


def safe_resolve_member(sandbox_dir: Path, member_name: str) -> Path:
    """Resolve *member_name* inside *sandbox_dir*, raising SecurityError on Zip-Slip traversal."""
    if not member_name or "\x00" in member_name:
        raise SecurityError(f"Invalid archive member path: {member_name!r}")

    cleaned = member_name.replace("\\", "/")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise SecurityError(f"Absolute archive member path forbidden: {member_name!r}")

    sandbox_root = Path(sandbox_dir).resolve()
    target = (sandbox_root / cleaned).resolve()
    if not target.is_relative_to(sandbox_root):
        raise SecurityError(f"Zip-Slip path traversal detected: {member_name!r}")
    return target


def _validate_tar_member(sandbox_root: Path, member: tarfile.TarInfo) -> Path:
    target = safe_resolve_member(sandbox_root, member.name)
    if member.issym() or member.islnk():
        link = (member.linkname or "").replace("\\", "/")
        if not link or link.startswith("/") or (len(link) >= 2 and link[1] == ":"):
            raise SecurityError(f"Escaping symlink/hardlink in tar archive: {member.name!r} -> {member.linkname!r}")
        if member.issym():
            link_target = (target.parent / link).resolve()
        else:
            link_target = (sandbox_root / link).resolve()
        if not link_target.is_relative_to(sandbox_root):
            raise SecurityError(f"Escaping symlink/hardlink in tar archive: {member.name!r} -> {member.linkname!r}")
    return target


def _validate_zip_member(sandbox_root: Path, info: zipfile.ZipInfo) -> Path:
    target = safe_resolve_member(sandbox_root, info.filename)
    unix_mode = (info.external_attr >> 16) & 0xFFFF
    if stat.S_ISLNK(unix_mode):
        raise SecurityError(f"Symlink entry forbidden in zip archive: {info.filename!r}")
    return target


def safe_extract_zip(src_zip: Path, extract_dir: Path) -> list[Path]:
    """Safely extract *src_zip* into *extract_dir* with Zip-Slip & symlink protection."""
    sandbox_root = Path(extract_dir).resolve()
    sandbox_root.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []

    with zipfile.ZipFile(src_zip, "r") as zf:
        for info in zf.infolist():
            target = _validate_zip_member(sandbox_root, info)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_f, open(target, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            extracted.append(target)
    return extracted


def safe_extract_tar(src_tar: Path, extract_dir: Path) -> list[Path]:
    """Safely extract *src_tar* (tar/tgz/tbz2/txz) into *extract_dir* with Zip-Slip protection."""
    sandbox_root = Path(extract_dir).resolve()
    sandbox_root.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []

    with tarfile.open(src_tar, "r:*") as tf:
        for member in tf.getmembers():
            target = _validate_tar_member(sandbox_root, member)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if member.issym() or member.islnk():
                continue
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            fobj = tf.extractfile(member)
            if fobj is not None:
                with fobj, open(target, "wb") as dst_f:
                    shutil.copyfileobj(fobj, dst_f)
                extracted.append(target)
    return extracted


def _pack_zip(src_dir: Path, dst_zip: Path) -> None:
    dst_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for item in sorted(src_dir.rglob("*")):
            if item.is_file():
                zf.write(item, arcname=item.relative_to(src_dir).as_posix())


def _pack_tar(src_dir: Path, dst_tar: Path, mode: str) -> None:
    dst_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dst_tar, mode) as tf:
        for item in sorted(src_dir.rglob("*")):
            if item.is_file():
                tf.add(item, arcname=item.relative_to(src_dir).as_posix())


def _find_7z_binary(custom_path: str = "") -> str | None:
    return which_binary("7zz", custom_path) or which_binary("7z", custom_path)


def _validate_extracted_tree(extract_dir: Path) -> None:
    """Verify no file or symlink inside *extract_dir* escapes *extract_dir*."""
    root = extract_dir.resolve()
    for item in extract_dir.rglob("*"):
        resolved = item.resolve()
        if not resolved.is_relative_to(root):
            raise SecurityError(f"Escaping path extracted: {item}")


class ArchiveHandler(BaseFormatHandler):
    """Archive handler: Tier 1 stdlib, universal file wrapping, Tier 2 7-Zip/7zz, comic-book renames, Zip-Slip guard."""

    id = "archive"
    priority = 25

    def is_available(self) -> bool:
        return True

    def discover_edges(self, registry: Any) -> list[ConversionEdge]:
        edges: list[ConversionEdge] = []
        seen: set[tuple[str, str]] = set()
        reg_arch = registry_exts(registry, FormatCategory.ARCHIVE)
        reg_all = registry_exts(registry)

        def _has(ext: str) -> bool:
            return not reg_arch or ext in reg_arch

        def _has_any(ext: str) -> bool:
            return not reg_all or ext in reg_all

        # 1. Comic-book zero-copy rename edges (cost 1.0)
        for comic, container in _COMIC_PAIRS:
            if _has_any(comic) and _has(container):
                for s, d in ((comic, container), (container, comic)):
                    if (s, d) not in seen:
                        seen.add((s, d))
                        edges.append(
                            ConversionEdge(src=s, dst=d, handler_id=self.id, cost=1.0, is_remux=True, is_lossless=True)
                        )

        # 2. Tier 1 stdlib archive <-> archive
        stdlib_present = [e for e in _STDLIB_ARCHIVE_FORMATS if _has(e)]
        for src in stdlib_present:
            for dst in stdlib_present:
                if src == dst or (src, dst) in seen:
                    continue
                seen.add((src, dst))
                edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=1.5, is_lossless=True))

        # 2b. ZIP-compatible packages (jar, apk, whl, xpi, ipa) -> archive containers
        for pkg in _ZIP_COMPAT_PACKAGES:
            if not _has_any(pkg):
                continue
            for dst in stdlib_present:
                if (pkg, dst) not in seen:
                    seen.add((pkg, dst))
                    edges.append(ConversionEdge(src=pkg, dst=dst, handler_id=self.id, cost=1.4, is_lossless=True))

        # 3. Tier 2 7-Zip / 7zz dynamic edges (excluding PE/ELF)
        has_7z = bool(_find_7z_binary())
        if has_7z:
            r_exts = sorted(e for e in _SEVENZIP_READ_FORMATS if e not in _SEVENZIP_EXCLUDED and _has(e))
            w_exts = sorted(e for e in _SEVENZIP_WRITE_FORMATS if e not in _SEVENZIP_EXCLUDED and _has(e))
            for src in r_exts:
                for dst in w_exts:
                    if src == dst or (src, dst) in seen:
                        continue
                    seen.add((src, dst))
                    edges.append(ConversionEdge(src=src, dst=dst, handler_id=self.id, cost=2.2, is_lossless=True))

        # 4. Universal file -> archive wrapping (is_wrapper=True sink edges: never used as intermediate!)
        wrap_targets = [e for e in _WRAP_ARCHIVE_TARGETS if _has(e)]
        if has_7z and _has("7z") and "7z" not in wrap_targets:
            wrap_targets.append("7z")
        archive_known = set(stdlib_present) | set(_ZIP_COMPAT_PACKAGES) | set(_SEVENZIP_READ_FORMATS)
        for src in sorted(reg_all):
            if src in archive_known or src in _SEVENZIP_EXCLUDED:
                continue
            for dst in wrap_targets:
                if (src, dst) not in seen:
                    seen.add((src, dst))
                    edges.append(
                        ConversionEdge(
                            src=src,
                            dst=dst,
                            handler_id=self.id,
                            cost=2.5,
                            is_lossless=True,
                            is_wrapper=True,
                        )
                    )

        return edges

    def convert(self, ctx: ConversionContext) -> Path:
        check_cancelled(ctx)
        src_ext = normalize_ext(ctx.src_ext or ctx.src_path.suffix)
        dst_ext = normalize_ext(ctx.dst_ext or ctx.dst_path.suffix)
        options = ctx.options or {}

        if src_ext in _SEVENZIP_EXCLUDED or dst_ext in _SEVENZIP_EXCLUDED:
            raise SecurityError(f"Executable container format forbidden: {src_ext} -> {dst_ext}")

        report_progress(ctx, 0.1)
        ctx.dst_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Comic-book zero-copy rename/copy
        for comic, container in _COMIC_PAIRS:
            if {src_ext, dst_ext} == {comic, container}:
                shutil.copy2(ctx.src_path, ctx.dst_path)
                report_progress(ctx, 1.0)
                return ctx.dst_path

        known_archive_inputs = (
            set(_STDLIB_ARCHIVE_FORMATS) | set(_ZIP_COMPAT_PACKAGES) | {"cbz", "cbt"} | set(_SEVENZIP_READ_FORMATS)
        )

        # 2. Direct single-file -> archive wrapping (when src is a regular non-archive file)
        if src_ext not in known_archive_inputs:
            return self._wrap_single_file(ctx, dst_ext, options)

        # 3. Sandbox extraction + repack for archive -> archive
        sandbox_base = Path(ctx.sandbox_dir) if ctx.sandbox_dir else ctx.dst_path.parent
        extract_dir = sandbox_base / f"_extract_{ctx.src_path.stem}"
        if extract_dir.exists():
            shutil.rmtree(extract_dir, ignore_errors=True)
        extract_dir.mkdir(parents=True, exist_ok=True)

        try:
            self._extract_to_sandbox(ctx, src_ext, extract_dir, options)
            check_cancelled(ctx)
            report_progress(ctx, 0.55)
            self._pack_from_sandbox(ctx, extract_dir, ctx.dst_path, dst_ext, options)
            report_progress(ctx, 1.0)
            return ctx.dst_path
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    def _wrap_single_file(self, ctx: ConversionContext, dst_ext: str, options: dict[str, Any]) -> Path:
        src_path = ctx.src_path
        dst_path = ctx.dst_path
        if dst_ext == "zip":
            with zipfile.ZipFile(dst_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(src_path, arcname=src_path.name)
        elif dst_ext in {"tar", "tgz", "tbz2", "txz"}:
            mode = {"tar": "w", "tgz": "w:gz", "tbz2": "w:bz2", "txz": "w:xz"}[dst_ext]
            with tarfile.open(dst_path, mode) as tf:
                tf.add(src_path, arcname=src_path.name)
        elif dst_ext in {"gz", "bz2", "xz", "lzma"}:
            opener = {
                "gz": gzip.open,
                "bz2": bz2.open,
                "xz": lambda p, m: lzma.open(p, m, format=lzma.FORMAT_XZ),
                "lzma": lambda p, m: lzma.open(p, m, format=lzma.FORMAT_ALONE),
            }[dst_ext]
            with open(src_path, "rb") as src_f, opener(dst_path, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
        elif dst_ext == "7z":
            sevenzip_exe = _find_7z_binary(str(options.get("sevenzip_path") or ""))
            if not sevenzip_exe:
                raise RuntimeError("7-Zip binary not available for .7z packing")
            run_cancellable_cli(
                [sevenzip_exe, "a", "-y", str(dst_path.resolve()), str(src_path.resolve())],
                cancel_event=ctx.cancel_event,
                error_prefix="7-Zip pack failed",
                register_process=options.get("_register_process"),
                unregister_process=options.get("_unregister_process"),
            )
        else:
            raise RuntimeError(f"Unsupported archive wrap target: {dst_ext}")
        report_progress(ctx, 1.0)
        return dst_path

    def _extract_to_sandbox(
        self,
        ctx: ConversionContext,
        src_ext: str,
        extract_dir: Path,
        options: dict[str, Any],
    ) -> None:
        src_path = ctx.src_path
        if src_ext in {"zip", "cbz"} or src_ext in _ZIP_COMPAT_PACKAGES:
            safe_extract_zip(src_path, extract_dir)
            return

        if src_ext in {"tar", "cbt", "tgz", "tbz2", "txz"}:
            safe_extract_tar(src_path, extract_dir)
            return

        if src_ext in {"gz", "bz2", "xz", "lzma"}:
            if src_ext != "lzma":
                try:
                    safe_extract_tar(src_path, extract_dir)
                    return
                except SecurityError:
                    raise
                except (tarfile.TarError, EOFError):
                    pass
            inner_name = src_path.stem or "payload"
            target = safe_resolve_member(extract_dir, inner_name)
            target.parent.mkdir(parents=True, exist_ok=True)
            opener = {"gz": gzip.open, "bz2": bz2.open, "xz": lzma.open, "lzma": lzma.open}[src_ext]
            with opener(src_path, "rb") as src_f, open(target, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f)
            return

        sevenzip_exe = _find_7z_binary(str(options.get("sevenzip_path") or ""))
        if sevenzip_exe and src_ext in _SEVENZIP_READ_FORMATS:
            list_res = run_cancellable_cli(
                [sevenzip_exe, "l", "-slt", str(src_path)],
                cancel_event=ctx.cancel_event,
                error_prefix="7-Zip list failed",
                register_process=options.get("_register_process"),
                unregister_process=options.get("_unregister_process"),
            )
            for line in list_res.stdout.splitlines():
                if line.startswith("Path = "):
                    member_path = line[7:].strip()
                    if member_path and member_path != str(src_path):
                        safe_resolve_member(extract_dir, member_path)
            run_cancellable_cli(
                [sevenzip_exe, "x", "-y", f"-o{extract_dir}", str(src_path)],
                cancel_event=ctx.cancel_event,
                error_prefix="7-Zip extract failed",
                register_process=options.get("_register_process"),
                unregister_process=options.get("_unregister_process"),
            )
            _validate_extracted_tree(extract_dir)
            return

        raise RuntimeError(f"Unsupported archive input format: {src_ext}")

    def _pack_from_sandbox(
        self,
        ctx: ConversionContext,
        extract_dir: Path,
        dst_path: Path,
        dst_ext: str,
        options: dict[str, Any],
    ) -> None:
        if dst_ext in {"zip", "cbz"}:
            _pack_zip(extract_dir, dst_path)
            return

        tar_modes = {
            "tar": "w",
            "cbt": "w",
            "tgz": "w:gz",
            "tbz2": "w:bz2",
            "txz": "w:xz",
        }
        if dst_ext in tar_modes:
            _pack_tar(extract_dir, dst_path, tar_modes[dst_ext])
            return

        if dst_ext in {"gz", "bz2", "xz", "lzma"}:
            files = [p for p in sorted(extract_dir.rglob("*")) if p.is_file()]
            if len(files) == 1:
                opener = {
                    "gz": gzip.open,
                    "bz2": bz2.open,
                    "xz": lambda p, m: lzma.open(p, m, format=lzma.FORMAT_XZ),
                    "lzma": lambda p, m: lzma.open(p, m, format=lzma.FORMAT_ALONE),
                }[dst_ext]
                with open(files[0], "rb") as src_f, opener(dst_path, "wb") as dst_f:
                    shutil.copyfileobj(src_f, dst_f)
            elif dst_ext == "lzma":
                tmp_tar = extract_dir.parent / f"{dst_path.stem}_lzma_tmp.tar"
                try:
                    _pack_tar(extract_dir, tmp_tar, "w")
                    with open(tmp_tar, "rb") as src_f, lzma.open(dst_path, "wb", format=lzma.FORMAT_ALONE) as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                finally:
                    tmp_tar.unlink(missing_ok=True)
            else:
                mode = {"gz": "w:gz", "bz2": "w:bz2", "xz": "w:xz"}[dst_ext]
                _pack_tar(extract_dir, dst_path, mode)
            return

        sevenzip_exe = _find_7z_binary(str(options.get("sevenzip_path") or ""))
        if sevenzip_exe and dst_ext in _SEVENZIP_WRITE_FORMATS:
            if dst_path.exists():
                dst_path.unlink()
            run_cancellable_cli(
                [sevenzip_exe, "a", "-y", str(dst_path.resolve()), str(extract_dir / "*")],
                cancel_event=ctx.cancel_event,
                error_prefix="7-Zip pack failed",
                register_process=options.get("_register_process"),
                unregister_process=options.get("_unregister_process"),
            )
            return

        raise RuntimeError(f"Unsupported archive output format: {dst_ext}")
