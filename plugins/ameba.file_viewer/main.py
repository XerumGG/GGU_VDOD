"""Official built-in GGU Viewer bridge plugin (zero top-level PySide6 imports)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
import ctypes
import getpass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Any

from ggu_vdod.core.plugins.sdk import AmebaPlugin, PluginContext

VIEWER_BINARY_NAME = "GGU_Viewer.exe"
VIEWER_ENV_VAR = "AMEBA_GGU_VIEWER_EXE"
THEME_FILENAME = "theme.json"
RECENT_FILES_FILENAME = "recent_files.json"
MAX_RECENT_FILES = 20
ARCHIVE_PEEK_DIRNAME = "ggu_viewer_archive_peek"

# Exact 62 candidate archive & disk-image extensions matching viewer-core::sniff::ALL_ARCHIVE_EXTENSIONS.
ACCEPTED_ARCHIVE_LAYER_A_EXTENSIONS: frozenset[str] = frozenset(
    {
        "zip",
        "sb3",
        "jar",
        "apk",
        "gmd2",
        "brarchive",
        "tar",
        "cbt",
        "tgz",
        "tbz2",
        "txz",
        "tzst",
        "gz",
        "bz2",
        "xz",
        "zst",
        "lzma",
        "7z",
        "cb7",
        "ar",
        "cpio",
        "wad",
        "b64",
        "ihex",
    }
)
ACCEPTED_ARCHIVE_LAYER_B_EXTENSIONS: frozenset[str] = frozenset(
    {
        "rar",
        "cbr",
        "iso",
        "udf",
        "dmg",
        "vhd",
        "vhdx",
        "vmdk",
        "qcow",
        "qcow2",
        "vdi",
        "mbr",
        "gpt",
        "apfs",
        "hfs",
        "ntfs",
        "fat",
        "ext",
        "squashfs",
        "cramfs",
        "wim",
        "simg",
        "cab",
        "msi",
        "nsis",
        "chm",
        "hxs",
        "rpm",
        "xar",
        "arj",
        "lzh",
        "z",
        "lzma86",
        "mslz",
        "mub",
        "pmd",
        "scap",
        "001",
    }
)
ACCEPTED_ARCHIVE_EXTENSIONS: frozenset[str] = (
    ACCEPTED_ARCHIVE_LAYER_A_EXTENSIONS | ACCEPTED_ARCHIVE_LAYER_B_EXTENSIONS
)
ACCEPTED_ARCHIVE_COMPOUND_SUFFIXES: tuple[str, ...] = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
)


def is_accepted_archive_path(path: str | Path) -> bool:
    """Return True when ``path`` matches one of the 62 archive candidates or compound tar suffixes."""
    name = Path(path).name.lower()
    if any(name.endswith(suffix) for suffix in ACCEPTED_ARCHIVE_COMPOUND_SUFFIXES):
        return True
    if "." not in name:
        return False
    ext = name.rsplit(".", 1)[-1]
    return ext in ACCEPTED_ARCHIVE_EXTENSIONS


# Exact 10 font extensions matching viewer-core::sniff::ALL_FONT_EXTENSIONS.
ACCEPTED_FONT_EXTENSIONS: tuple[str, ...] = (
    "ttf",
    "otf",
    "ttc",
    "otc",
    "woff",
    "woff2",
    "pfb",
    "pfa",
    "bdf",
    "pcf",
)

# Exact 2 photometric lighting extensions matching viewer-core::sniff::ALL_PHOTOMETRIC_EXTENSIONS.
ACCEPTED_PHOTOMETRIC_EXTENSIONS: tuple[str, ...] = (
    "ies",
    "ldt",
)


def is_accepted_font_path(path: str | Path) -> bool:
    """Return True when ``path`` matches one of the 10 font extensions."""
    name = Path(path).name.lower()
    if "." not in name:
        return False
    return name.rsplit(".", 1)[-1] in ACCEPTED_FONT_EXTENSIONS


def is_accepted_photometric_path(path: str | Path) -> bool:
    """Return True when ``path`` matches one of the 2 photometric lighting extensions."""
    name = Path(path).name.lower()
    if "." not in name:
        return False
    return name.rsplit(".", 1)[-1] in ACCEPTED_PHOTOMETRIC_EXTENSIONS

RTL_LANG_CODES = frozenset({"ar", "he", "fa", "ur"})

THEME_TOKEN_KEYS: tuple[str, ...] = (
    "surface_bg",
    "tab_strip_bg",
    "tab_active_bg",
    "tab_inactive_bg",
    "border",
    "text_primary",
    "text_muted",
    "accent",
    "danger",
    "checker_a",
    "checker_b",
)


def sanitize_pipe_username(username: str | None = None) -> str:
    """Sanitize OS username for single-instance Windows Named Pipe naming."""
    raw = username if username is not None else getpass.getuser()
    return re.sub(r"[^a-z0-9_]", "_", str(raw or "").lower()) or "default"


def get_viewer_pipe_name(username: str | None = None) -> str:
    """Return the pinned per-user Windows Named Pipe path for GGU_Viewer.exe."""
    return rf"\\.\pipe\ameba_ggu_viewer_{sanitize_pipe_username(username)}"


def resolve_repo_root() -> Path:
    """Resolve the repository root relative to plugins/ameba.file_viewer/main.py."""
    return Path(__file__).resolve().parents[2]


def resolve_viewer_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve GGU_Viewer.exe following the pinned precedence contract.

    Lookup order:
      1. Env var ``AMEBA_GGU_VIEWER_EXE`` (if set and exists)
      2. Dev builds: ``<repo_root>/viewer-rs/target/release/GGU_Viewer.exe``,
         then ``<repo_root>/viewer-rs/target/debug/GGU_Viewer.exe``
      3. Frozen builds: ``<_MEIPASS>/GGU_Viewer.exe``,
         ``<app_dir>/_internal/GGU_Viewer.exe``, ``<app_dir>/GGU_Viewer.exe``
      4. Layer B DependencyManager: ``ctx.deps.get_binary("ggu-viewer")``
    """
    env_override = os.environ.get(VIEWER_ENV_VAR, "").strip()
    if env_override:
        env_path = Path(env_override)
        if env_path.is_file():
            return env_path

    root = Path(repo_root) if repo_root is not None else resolve_repo_root()
    for profile in ("release", "debug"):
        dev_candidate = root / "viewer-rs" / "target" / profile / VIEWER_BINARY_NAME
        if dev_candidate.is_file():
            return dev_candidate

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mei_candidate = Path(meipass) / VIEWER_BINARY_NAME
        if mei_candidate.is_file():
            return mei_candidate

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
        for frozen_candidate in (
            app_dir / "_internal" / VIEWER_BINARY_NAME,
            app_dir / VIEWER_BINARY_NAME,
        ):
            if frozen_candidate.is_file():
                return frozen_candidate

    if ctx is not None:
        try:
            managed = ctx.deps.get_binary("ggu-viewer")
            if managed is not None and Path(managed).is_file():
                return Path(managed)
        except Exception:
            pass

    return None


def resolve_magick_binary(ctx: PluginContext | None = None) -> Path | None:
    """Resolve optional ImageMagick binary from Layer B first, then system PATH."""
    if ctx is not None:
        for bin_name in ("magick", None):
            try:
                candidate = ctx.deps.get_binary("imagemagick", bin_name)
                if candidate is not None and Path(candidate).is_file():
                    return Path(candidate)
            except Exception:
                continue

    which_magick = shutil.which("magick")
    if which_magick:
        path = Path(which_magick)
        if path.is_file():
            return path
    return None


def resolve_mpv_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve optional libmpv-2.dll from Layer B first, then viewer exe dir / PATH."""
    if ctx is not None:
        for bin_name in ("libmpv", None):
            try:
                candidate = ctx.deps.get_binary("libmpv", bin_name)
                if candidate is not None and Path(candidate).is_file():
                    return Path(candidate)
            except Exception:
                continue

    viewer_exe = resolve_viewer_binary(ctx, repo_root=repo_root)
    if viewer_exe is not None:
        sibling = viewer_exe.parent / "libmpv-2.dll"
        if sibling.is_file():
            return sibling

    which_mpv = shutil.which("libmpv-2.dll")
    if which_mpv:
        path = Path(which_mpv)
        if path.is_file():
            return path
    return None


def resolve_ffmpeg_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Resolve ffmpeg binary from Layer B first, then bundled app/repo dir, then PATH."""
    if ctx is not None:
        for bin_name in ("ffmpeg", None):
            try:
                candidate = ctx.deps.get_binary("ffmpeg", bin_name)
                if candidate is not None and Path(candidate).is_file():
                    return Path(candidate)
            except Exception:
                continue

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
        for frozen_candidate in (
            app_dir / "ffmpeg" / "ffmpeg.exe",
            app_dir / "_internal" / "ffmpeg" / "ffmpeg.exe",
        ):
            if frozen_candidate.is_file():
                return frozen_candidate

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mei_candidate = Path(meipass) / "ffmpeg" / "ffmpeg.exe"
        if mei_candidate.is_file():
            return mei_candidate

    root = Path(repo_root) if repo_root is not None else resolve_repo_root()
    repo_candidate = root / "ffmpeg" / "ffmpeg.exe"
    if repo_candidate.is_file():
        return repo_candidate

    which_ffmpeg = shutil.which("ffmpeg")
    if which_ffmpeg:
        path = Path(which_ffmpeg)
        if path.is_file():
            return path
    return None


def _find_binary_depth(root: Path, filename: str, max_depth: int = 3) -> Path | None:
    """Breadth-first search for ``filename`` under ``root`` up to ``max_depth`` levels deep."""
    if not root.is_dir():
        return None
    target_lower = filename.lower()
    frontier: list[Path] = [root]
    for depth in range(max_depth + 1):
        next_frontier: list[Path] = []
        for current in frontier:
            direct = current / filename
            if direct.is_file():
                return direct
            try:
                entries = sorted(current.iterdir(), key=lambda p: p.name.lower(), reverse=True)
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_file() and entry.name.lower() == target_lower:
                        return entry
                except OSError:
                    continue
            if depth < max_depth:
                for entry in entries:
                    try:
                        if entry.is_dir() and not entry.is_symlink():
                            next_frontier.append(entry)
                    except OSError:
                        continue
        frontier = next_frontier
        if not frontier:
            break
    return None


def _default_deps_root_dir() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "AMEBA_Studio" / "deps"
        return Path.home() / "AppData" / "Local" / "AMEBA_Studio" / "deps"
    return Path.home() / ".local" / "share" / "AMEBA_Studio" / "deps"


def resolve_mutool_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
    deps_base_dir: Path | str | None = None,
) -> Path | None:
    """Resolve optional MuPDF ``mutool.exe`` binary.

    Lookup order:
      1. Layer B ``ctx.deps.get_binary("mupdf", "mutool")`` / ``get_binary("mupdf")``
      2. Recursive depth-3 search inside ``%LOCALAPPDATA%\\AMEBA_Studio\\deps\\mupdf\\``
         (or ``deps_base_dir/mupdf`` when specified)
      3. Bundled / frozen / viewer-sibling / dev directories
      4. ``shutil.which("mutool")``
    """
    exe_name = "mutool.exe" if sys.platform == "win32" else "mutool"

    if ctx is not None:
        for bin_name in ("mutool", "mupdf", None):
            try:
                candidate = ctx.deps.get_binary("mupdf", bin_name)
                if candidate is not None and Path(candidate).is_file():
                    return Path(candidate)
            except Exception:
                continue

    if deps_base_dir is not None:
        mupdf_roots = [Path(deps_base_dir) / "mupdf"]
    else:
        mupdf_roots = []
        if ctx is not None:
            deps_obj = getattr(ctx, "deps", None)
            mgr = (
                getattr(deps_obj, "_dep_manager", None)
                or getattr(deps_obj, "_manager", None)
                or getattr(deps_obj, "manager", None)
            )
            mgr_base = getattr(mgr, "_base_dir", None)
            if mgr_base is not None:
                mupdf_roots.append(Path(mgr_base) / "mupdf")
        default_mupdf_root = _default_deps_root_dir() / "mupdf"
        if not mupdf_roots:
            mupdf_roots.append(default_mupdf_root)

    for mupdf_root in mupdf_roots:
        found = _find_binary_depth(mupdf_root, exe_name, max_depth=3)
        if found is not None:
            return found

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
        for frozen_candidate in (
            app_dir / "mupdf" / exe_name,
            app_dir / "_internal" / "mupdf" / exe_name,
            app_dir / exe_name,
        ):
            if frozen_candidate.is_file():
                return frozen_candidate

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        for mei_candidate in (
            Path(meipass) / "mupdf" / exe_name,
            Path(meipass) / exe_name,
        ):
            if mei_candidate.is_file():
                return mei_candidate

    viewer_exe = resolve_viewer_binary(ctx, repo_root=repo_root)
    if viewer_exe is not None:
        sibling = viewer_exe.parent / exe_name
        if sibling.is_file():
            return sibling

    root = Path(repo_root) if repo_root is not None else resolve_repo_root()
    repo_candidate = root / "mupdf" / exe_name
    if repo_candidate.is_file():
        return repo_candidate

    which_mutool = shutil.which("mutool")
    if which_mutool:
        path = Path(which_mutool)
        if path.is_file():
            return path
    return None


def resolve_pdfium_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
    deps_base_dir: Path | str | None = None,
) -> Path | None:
    """Resolve optional PDFium shared library (``pdfium.dll``).

    Lookup order:
      1. Layer B ``ctx.deps.get_binary("pdfium")``
      2. Recursive depth-3 search inside ``%LOCALAPPDATA%\\AMEBA_Studio\\deps\\pdfium\\``
         (or ``deps_base_dir/pdfium`` when specified)
      3. Bundled / frozen / viewer-sibling / dev directories
      4. ``shutil.which("pdfium.dll")``
    """
    lib_name = "pdfium.dll" if sys.platform == "win32" else "libpdfium.so"

    if ctx is not None:
        for bin_name in ("pdfium", None):
            try:
                candidate = ctx.deps.get_binary("pdfium", bin_name)
                if candidate is not None and Path(candidate).is_file():
                    return Path(candidate)
            except Exception:
                continue

    if deps_base_dir is not None:
        pdfium_roots = [Path(deps_base_dir) / "pdfium"]
    else:
        pdfium_roots = []
        if ctx is not None:
            deps_obj = getattr(ctx, "deps", None)
            mgr = (
                getattr(deps_obj, "_dep_manager", None)
                or getattr(deps_obj, "_manager", None)
                or getattr(deps_obj, "manager", None)
            )
            mgr_base = getattr(mgr, "_base_dir", None)
            if mgr_base is not None:
                pdfium_roots.append(Path(mgr_base) / "pdfium")
        if not pdfium_roots:
            pdfium_roots.append(_default_deps_root_dir() / "pdfium")

    for pdfium_root in pdfium_roots:
        found = _find_binary_depth(pdfium_root, lib_name, max_depth=3)
        if found is not None:
            return found

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
        for frozen_candidate in (
            app_dir / "pdfium" / "bin" / lib_name,
            app_dir / "pdfium" / lib_name,
            app_dir / "_internal" / "pdfium" / "bin" / lib_name,
            app_dir / "_internal" / "pdfium" / lib_name,
            app_dir / lib_name,
        ):
            if frozen_candidate.is_file():
                return frozen_candidate

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        for mei_candidate in (
            Path(meipass) / "pdfium" / "bin" / lib_name,
            Path(meipass) / "pdfium" / lib_name,
            Path(meipass) / lib_name,
        ):
            if mei_candidate.is_file():
                return mei_candidate

    viewer_exe = resolve_viewer_binary(ctx, repo_root=repo_root)
    if viewer_exe is not None:
        sibling = viewer_exe.parent / lib_name
        if sibling.is_file():
            return sibling

    root = Path(repo_root) if repo_root is not None else resolve_repo_root()
    for repo_candidate in (
        root / "pdfium" / "bin" / lib_name,
        root / "pdfium" / lib_name,
    ):
        if repo_candidate.is_file():
            return repo_candidate

    which_pdfium = shutil.which(lib_name)
    if which_pdfium:
        path = Path(which_pdfium)
        if path.is_file():
            return path
    return None


def _find_assimp_depth(root: Path, max_depth: int = 3) -> Path | None:
    """Breadth-first scan for Assimp DLL (preferred) or CLI executable under ``root``."""
    if not root.is_dir():
        return None
    exact_names = (
        ("assimp-vc145-mt.dll", "assimp.dll", "assimp.exe")
        if sys.platform == "win32"
        else ("libassimp.so", "assimp")
    )
    wildcard_prefix = "assimp" if sys.platform == "win32" else "libassimp"
    wildcard_suffix = ".dll" if sys.platform == "win32" else ".so"

    frontier: list[Path] = [root]
    for depth in range(max_depth + 1):
        next_frontier: list[Path] = []
        for current in frontier:
            for exact in exact_names:
                direct = current / exact
                if direct.is_file():
                    return direct
            try:
                entries = sorted(current.iterdir(), key=lambda p: p.name.lower(), reverse=True)
            except OSError:
                continue
            for entry in entries:
                try:
                    if not entry.is_file():
                        continue
                    low = entry.name.lower()
                    if low.startswith(wildcard_prefix) and low.endswith(wildcard_suffix):
                        return entry
                except OSError:
                    continue
            if depth < max_depth:
                for entry in entries:
                    try:
                        if entry.is_dir() and not entry.is_symlink():
                            next_frontier.append(entry)
                    except OSError:
                        continue
        frontier = next_frontier
        if not frontier:
            break
    return None


def resolve_assimp_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
    deps_base_dir: Path | str | None = None,
) -> Path | None:
    """Resolve optional Assimp shared library (``assimp-vc145-mt.dll`` / ``assimp*.dll``) or CLI.

    Lookup order:
      1. Layer B ``ctx.deps.get_binary("assimp")``
      2. Breadth-first depth-3 search inside ``%LOCALAPPDATA%\\AMEBA_Studio\\deps\\assimp\\``
         (or ``deps_base_dir/assimp`` when specified)
      3. Bundled / frozen / viewer-sibling / repo directories
      4. System ``PATH`` (``assimp-vc145-mt.dll``, ``assimp.dll``, ``assimp.exe``)
    """
    if ctx is not None:
        for bin_name in ("assimp", None):
            try:
                candidate = ctx.deps.get_binary("assimp", bin_name)
                if candidate is not None and Path(candidate).is_file():
                    return Path(candidate)
            except Exception:
                continue

    if deps_base_dir is not None:
        assimp_roots = [Path(deps_base_dir) / "assimp"]
    else:
        assimp_roots = []
        if ctx is not None:
            deps_obj = getattr(ctx, "deps", None)
            mgr = (
                getattr(deps_obj, "_dep_manager", None)
                or getattr(deps_obj, "_manager", None)
                or getattr(deps_obj, "manager", None)
            )
            mgr_base = getattr(mgr, "_base_dir", None)
            if mgr_base is not None:
                assimp_roots.append(Path(mgr_base) / "assimp")
        if not assimp_roots:
            assimp_roots.append(_default_deps_root_dir() / "assimp")

    for assimp_root in assimp_roots:
        found = _find_assimp_depth(assimp_root, max_depth=3)
        if found is not None:
            return found

    if sys.platform == "win32":
        rel_candidates = (
            Path("assimp") / "Release" / "assimp-vc145-mt.dll",
            Path("assimp") / "assimp-vc145-mt.dll",
            Path("assimp") / "assimp.dll",
            Path("assimp") / "assimp.exe",
            Path("assimp-vc145-mt.dll"),
            Path("assimp.dll"),
            Path("assimp.exe"),
        )
        which_names = ("assimp-vc145-mt.dll", "assimp.dll", "assimp.exe")
    else:
        rel_candidates = (
            Path("assimp") / "libassimp.so",
            Path("assimp") / "assimp",
            Path("libassimp.so"),
        )
        which_names = ("libassimp.so", "assimp")

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
        for base in (app_dir, app_dir / "_internal"):
            for rel in rel_candidates:
                frozen_candidate = base / rel
                if frozen_candidate.is_file():
                    return frozen_candidate

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mei_dir = Path(meipass)
        for rel in rel_candidates:
            mei_candidate = mei_dir / rel
            if mei_candidate.is_file():
                return mei_candidate

    viewer_exe = resolve_viewer_binary(ctx, repo_root=repo_root)
    if viewer_exe is not None:
        for rel in rel_candidates:
            sibling = viewer_exe.parent / rel
            if sibling.is_file():
                return sibling

    root = Path(repo_root) if repo_root is not None else resolve_repo_root()
    for rel in rel_candidates[:4]:
        repo_candidate = root / rel
        if repo_candidate.is_file():
            return repo_candidate

    for name in which_names:
        found_on_path = shutil.which(name)
        if found_on_path:
            path = Path(found_on_path)
            if path.is_file():
                return path
    return None


def _blender_version_key(path: Path) -> tuple[int, ...]:
    """Extract numeric version tuple from a ``Blender X.Y`` directory name."""
    match = re.search(r"blender\s+(\d+(?:\.\d+)*)", path.parent.name, flags=re.IGNORECASE)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def resolve_blender_binary(*, blender_root: Path | str | None = None) -> Path | None:
    """Resolve newest installed ``blender.exe`` (Program Files first, then system ``PATH``)."""
    roots: list[Path] = []
    if blender_root is not None:
        roots.append(Path(blender_root))
    elif sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramW6432"):
            raw = os.environ.get(env_key, "").strip()
            if raw:
                candidate = Path(raw) / "Blender Foundation"
                if candidate not in roots:
                    roots.append(candidate)
        default_root = Path(r"C:\Program Files\Blender Foundation")
        if default_root not in roots:
            roots.append(default_root)

    exe_name = "blender.exe" if sys.platform == "win32" else "blender"
    found: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for child in root.iterdir():
                if not child.is_dir():
                    continue
                if not child.name.lower().startswith("blender"):
                    continue
                exe = child / exe_name
                if exe.is_file():
                    found.append(exe)
        except OSError:
            continue

    if found:
        found.sort(key=lambda p: (_blender_version_key(p), p.parent.name.lower()), reverse=True)
        return found[0]

    which_blender = shutil.which("blender")
    if which_blender:
        path = Path(which_blender)
        if path.is_file():
            return path
    return None


def _is_under_dir(candidate: Path, forbidden: Path) -> bool:
    try:
        cand_resolved = candidate.resolve()
        forb_resolved = forbidden.resolve()
        return cand_resolved == forb_resolved or cand_resolved.is_relative_to(forb_resolved)
    except OSError:
        return True


def _is_valid_sevenz_executable(
    candidate: Path,
    *,
    reject_cwd: bool = False,
    archive_dir: Path | None = None,
) -> Path | None:
    """Return resolved candidate if it is a safe, non-symlink file outside untrusted dirs."""
    try:
        if not candidate.is_absolute():
            return None
        if candidate.is_symlink() or not candidate.is_file():
            return None
        resolved = candidate.resolve()
        if not resolved.is_file():
            return None
    except OSError:
        return None

    peek_root = Path(tempfile.gettempdir()) / ARCHIVE_PEEK_DIRNAME
    if _is_under_dir(resolved, peek_root):
        return None

    if archive_dir is not None and _is_under_dir(resolved, archive_dir):
        return None

    if reject_cwd:
        try:
            cwd_resolved = Path.cwd().resolve()
            if resolved == cwd_resolved or resolved.is_relative_to(cwd_resolved):
                return None
        except OSError:
            return None

    return resolved


def _sevenz_trusted_path_lookup(exe_name: str, *, archive_dir: Path | None = None) -> Path | None:
    """Search only explicit, absolute PATH entries — never cwd, relative entries, or temp peek."""
    raw_path = os.environ.get("PATH", "")
    if not raw_path:
        return None
    for entry in raw_path.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned or cleaned in (".", ".."):
            continue
        if not os.path.isabs(cleaned):
            continue
        dir_path = Path(cleaned)
        if not dir_path.is_dir():
            continue
        checked = _is_valid_sevenz_executable(
            dir_path / exe_name,
            reject_cwd=True,
            archive_dir=archive_dir,
        )
        if checked is not None:
            return checked
    return None


def resolve_sevenz_binary(
    ctx: PluginContext | None = None,
    *,
    repo_root: Path | str | None = None,
    deps_base_dir: Path | str | None = None,
    archive_dir: Path | str | None = None,
) -> Path | None:
    """Resolve optional 7-Zip CLI (``7z.exe``, never ``7zr.exe``) from trusted locations only.

    Lookup order:
      1. Layer B ``ctx.deps.get_binary("7zip")`` / ``get_binary("7zip", "7z")``
      2. Breadth-first depth-3 search inside ``%LOCALAPPDATA%\\AMEBA_Studio\\deps\\7zip\\``
         (or ``deps_base_dir/7zip`` when specified)
      3. Standard Windows install path ``C:\\Program Files\\7-Zip\\7z.exe``
         (plus ``%ProgramFiles%`` / ``%ProgramW6432%``)
      4. Validated app-relative locations up to 4 ancestors of the app/viewer executable
      5. Trusted absolute ``PATH`` entries

    Never resolves from ``cwd``, an archive directory, or ``%TEMP%\\ggu_viewer_archive_peek``.
    """
    exe_name = "7z.exe" if sys.platform == "win32" else "7z"
    forbidden_archive = Path(archive_dir) if archive_dir is not None else None

    if ctx is not None:
        for bin_name in ("7zip", "7z", None):
            try:
                candidate = ctx.deps.get_binary("7zip", bin_name)
                if candidate is not None:
                    checked = _is_valid_sevenz_executable(
                        Path(candidate),
                        archive_dir=forbidden_archive,
                    )
                    if checked is not None:
                        return checked
            except Exception:
                continue

    if deps_base_dir is not None:
        sevenz_roots = [Path(deps_base_dir) / "7zip"]
    else:
        sevenz_roots = []
        if ctx is not None:
            deps_obj = getattr(ctx, "deps", None)
            mgr = (
                getattr(deps_obj, "_dep_manager", None)
                or getattr(deps_obj, "_manager", None)
                or getattr(deps_obj, "manager", None)
            )
            mgr_base = getattr(mgr, "_base_dir", None)
            if mgr_base is not None:
                sevenz_roots.append(Path(mgr_base) / "7zip")
        if not sevenz_roots:
            sevenz_roots.append(_default_deps_root_dir() / "7zip")

    for sevenz_root in sevenz_roots:
        found = _find_binary_depth(sevenz_root, exe_name, max_depth=3)
        if found is not None:
            checked = _is_valid_sevenz_executable(found, archive_dir=forbidden_archive)
            if checked is not None:
                return checked

    if sys.platform == "win32":
        pf_candidates: list[Path] = []
        for env_key in ("ProgramFiles", "ProgramW6432"):
            raw_pf = os.environ.get(env_key, "").strip()
            if raw_pf:
                pf_path = Path(raw_pf) / "7-Zip" / exe_name
                if pf_path not in pf_candidates:
                    pf_candidates.append(pf_path)
        default_pf = Path(r"C:\Program Files\7-Zip") / exe_name
        if default_pf not in pf_candidates:
            pf_candidates.append(default_pf)
        for pf_candidate in pf_candidates:
            checked = _is_valid_sevenz_executable(pf_candidate, archive_dir=forbidden_archive)
            if checked is not None:
                return checked

    # Validated app-relative locations (up to 4 ancestors above executable / viewer binary).
    app_bases: list[Path] = []
    if getattr(sys, "frozen", False):
        app_bases.append(Path(sys.executable).resolve().parent)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        app_bases.append(Path(meipass))
    viewer_exe = resolve_viewer_binary(ctx, repo_root=repo_root)
    if viewer_exe is not None:
        viewer_parent = viewer_exe.resolve().parent
        if viewer_parent not in app_bases:
            app_bases.append(viewer_parent)

    for base_dir in app_bases:
        direct_candidates = (
            base_dir / exe_name,
            base_dir / "_internal" / "7zip" / exe_name,
            base_dir / "_internal" / "7-Zip" / exe_name,
            base_dir / "_internal" / exe_name,
        )
        for direct in direct_candidates:
            checked = _is_valid_sevenz_executable(direct, archive_dir=forbidden_archive)
            if checked is not None:
                return checked

        current = base_dir
        for _level in range(5):  # base_dir plus up to 4 ancestors
            for sub in ("7zip", "7-Zip"):
                checked = _is_valid_sevenz_executable(
                    current / sub / exe_name,
                    archive_dir=forbidden_archive,
                )
                if checked is not None:
                    return checked
            parent = current.parent
            if parent == current:
                break
            current = parent

    return _sevenz_trusted_path_lookup(exe_name, archive_dir=forbidden_archive)


def _resolve_active_palette(explicit_palette: dict[str, Any] | None = None) -> dict[str, str]:
    """Fetch the active AMEBA theme palette dictionary without hardcoding colors."""
    if isinstance(explicit_palette, dict) and explicit_palette:
        return {str(k): str(v) for k, v in explicit_palette.items() if v is not None}

    qt_widgets = sys.modules.get("PySide6.QtWidgets")
    if qt_widgets is not None:
        qapp_cls = getattr(qt_widgets, "QApplication", None)
        if qapp_cls is not None:
            app = qapp_cls.instance()
            if app is not None:
                prop = app.property("ggu_theme")
                if isinstance(prop, dict) and prop:
                    return {str(k): str(v) for k, v in prop.items() if v is not None}

    try:
        from ggu_vdod.config.manager import settings_manager

        cfg_theme = settings_manager.get("theme_colors")
        if isinstance(cfg_theme, dict) and cfg_theme:
            return {str(k): str(v) for k, v in cfg_theme.items() if v is not None}
    except Exception:
        pass

    try:
        from ggu_vdod.ui.qt.theme import DEFAULT_THEME

        return {str(k): str(v) for k, v in DEFAULT_THEME.items() if v is not None}
    except Exception:
        return {}


def build_viewer_theme_payload(palette: dict[str, Any] | None = None) -> dict[str, str]:
    """Map AMEBA's active theme palette to the 10+1 GGU Viewer theme JSON tokens."""
    src = _resolve_active_palette(palette)

    def _pick(*keys: str) -> str:
        for key in keys:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    return {
        "surface_bg": _pick("window_background", "bg"),
        "tab_strip_bg": _pick("input_background", "surface_2"),
        "tab_active_bg": _pick("panel_background", "panel_bg"),
        "tab_inactive_bg": _pick("log_background", "sidebar_bg", "window_background"),
        "border": _pick("border"),
        "text_primary": _pick("text"),
        "text_muted": _pick("muted_text", "muted"),
        "accent": _pick("accent"),
        "danger": _pick("danger", "warning", "warn"),
        "checker_a": _pick("media_background", "bg_elevated", "input_background"),
        "checker_b": _pick("panel_background", "panel_bg", "window_background"),
    }


def _atomic_write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return path


def export_theme_json(
    data_dir: Path | str,
    palette: dict[str, Any] | None = None,
) -> Path:
    """Write the 10+1 GGU Viewer theme tokens atomically to ``<data_dir>/theme.json``."""
    target = Path(data_dir) / THEME_FILENAME
    payload = build_viewer_theme_payload(palette)
    return _atomic_write_json(target, payload)


def build_ipc_payload(
    paths: Sequence[str | Path],
    *,
    theme_json: Path | str,
    locale: str = "en",
    magick_path: Path | str | None = None,
    mpv_path: Path | str | None = None,
    ffmpeg_path: Path | str | None = None,
    mutool_path: Path | str | None = None,
    pdfium_path: Path | str | None = None,
    assimp_path: Path | str | None = None,
    blender_path: Path | str | None = None,
    sevenz_path: Path | str | None = None,
    ameba_ipc: str | None = None,
) -> dict[str, Any]:
    """Construct the pinned single-instance JSON line payload for GGU_Viewer.exe."""
    return {
        "op": "open_files",
        "paths": [str(Path(p)) for p in paths if str(p).strip()],
        "theme_json": str(theme_json),
        "locale": str(locale or "en").strip() or "en",
        "magick_path": str(magick_path) if magick_path else None,
        "mpv_path": str(mpv_path) if mpv_path else None,
        "ffmpeg_path": str(ffmpeg_path) if ffmpeg_path else None,
        "mutool_path": str(mutool_path) if mutool_path else None,
        "pdfium_path": str(pdfium_path) if pdfium_path else None,
        "assimp_path": str(assimp_path) if assimp_path else None,
        "blender_path": str(blender_path) if blender_path else None,
        "sevenz_path": str(sevenz_path) if sevenz_path else None,
        "ameba_ipc": str(ameba_ipc) if ameba_ipc else None,
    }


def encode_ipc_line(payload: dict[str, Any]) -> bytes:
    """Serialize an IPC payload to a single UTF-8 JSON line terminated by newline."""
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


def send_named_pipe_message(
    pipe_name: str,
    payload: dict[str, Any],
    *,
    timeout_ms: int = 250,
) -> bool:
    """Attempt to deliver a JSON line message to a running GGU_Viewer.exe Named Pipe."""
    if sys.platform != "win32" or not pipe_name:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        wait_ok = kernel32.WaitNamedPipeW(str(pipe_name), int(max(1, timeout_ms)))
        if not wait_ok:
            return False
    except Exception:
        return False

    wire_bytes = encode_ipc_line(payload)
    try:
        with open(pipe_name, "wb", buffering=0) as pipe_handle:
            pipe_handle.write(wire_bytes)
            pipe_handle.flush()
        return True
    except OSError:
        return False


def build_launch_command(
    exe_path: Path | str,
    paths: Sequence[str | Path],
    *,
    theme_json: Path | str,
    locale: str = "en",
    magick_path: Path | str | None = None,
    mpv_path: Path | str | None = None,
    ffmpeg_path: Path | str | None = None,
    mutool_path: Path | str | None = None,
    pdfium_path: Path | str | None = None,
    assimp_path: Path | str | None = None,
    blender_path: Path | str | None = None,
    sevenz_path: Path | str | None = None,
    ameba_ipc: str | None = None,
) -> list[str]:
    """Build the pinned CLI argv list for launching GGU_Viewer.exe."""
    cmd = [
        str(exe_path),
        "--theme-json",
        str(theme_json),
        "--locale",
        str(locale or "en").strip() or "en",
    ]
    if magick_path:
        cmd.extend(["--magick-path", str(magick_path)])
    if mpv_path:
        cmd.extend(["--mpv-path", str(mpv_path)])
    if ffmpeg_path:
        cmd.extend(["--ffmpeg-path", str(ffmpeg_path)])
    if mutool_path:
        cmd.extend(["--mutool-path", str(mutool_path)])
    if pdfium_path:
        cmd.extend(["--pdfium-path", str(pdfium_path)])
    if assimp_path:
        cmd.extend(["--assimp-path", str(assimp_path)])
    if blender_path:
        cmd.extend(["--blender-path", str(blender_path)])
    if sevenz_path:
        cmd.extend(["--sevenz-path", str(sevenz_path)])
    if ameba_ipc:
        cmd.extend(["--ameba-ipc", str(ameba_ipc)])
    for raw in paths:
        cleaned = str(raw).strip()
        if cleaned:
            cmd.append(str(Path(cleaned)))
    return cmd


def launch_viewer_process(
    exe_path: Path | str,
    paths: Sequence[str | Path],
    *,
    theme_json: Path | str,
    locale: str = "en",
    magick_path: Path | str | None = None,
    mpv_path: Path | str | None = None,
    ffmpeg_path: Path | str | None = None,
    mutool_path: Path | str | None = None,
    pdfium_path: Path | str | None = None,
    assimp_path: Path | str | None = None,
    blender_path: Path | str | None = None,
    sevenz_path: Path | str | None = None,
    ameba_ipc: str | None = None,
) -> subprocess.Popen[Any]:
    """Launch GGU_Viewer.exe non-blocking via ``subprocess.Popen``."""
    cmd = build_launch_command(
        exe_path,
        paths,
        theme_json=theme_json,
        locale=locale,
        magick_path=magick_path,
        mpv_path=mpv_path,
        ffmpeg_path=ffmpeg_path,
        mutool_path=mutool_path,
        pdfium_path=pdfium_path,
        assimp_path=assimp_path,
        blender_path=blender_path,
        sevenz_path=sevenz_path,
        ameba_ipc=ameba_ipc,
    )
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _is_private_mode() -> bool:
    try:
        from ggu_vdod.core.cache_policy import get_cache_policy

        return bool(get_cache_policy().is_private())
    except Exception:
        return False


def _resolve_active_locale(ctx: PluginContext | None = None) -> str:
    if ctx is not None:
        getter = getattr(ctx.i18n, "_locale_getter", None)
        if callable(getter):
            try:
                loc = str(getter() or "").strip()
                if loc:
                    return loc
            except Exception:
                pass
    try:
        from ggu_vdod.services.i18n import i18n

        loc = str(i18n.get_active_language() or "").strip()
        if loc:
            return loc
    except Exception:
        pass
    return "en"


class Plugin(AmebaPlugin):
    """AMEBA Studio Desktop bridge plugin for the standalone GGU Viewer binary."""

    def __init__(self) -> None:
        self._ctx: PluginContext | None = None
        self._theme_getter: Callable[[], dict[str, Any] | None] | None = None
        self._ameba_ipc_getter: Callable[[], str | None] | None = None
        self._recent_files: list[str] = []
        self._widget_ref: Any = None
        self._lock = threading.RLock()

    def bind_host(
        self,
        *,
        theme_getter: Callable[[], dict[str, Any] | None] | None = None,
        ameba_ipc_getter: Callable[[], str | None] | None = None,
    ) -> None:
        """Optionally bind host callbacks without coupling core activation to PySide6."""
        self._theme_getter = theme_getter
        self._ameba_ipc_getter = ameba_ipc_getter

    def _load_recent_files(self, ctx: PluginContext) -> list[str]:
        recent_path = ctx.data_dir / RECENT_FILES_FILENAME
        if not recent_path.is_file():
            return []
        try:
            raw = json.loads(recent_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, list):
            return []
        result: list[str] = []
        for item in raw:
            if isinstance(item, str) and item.strip() and item not in result:
                result.append(item.strip())
            if len(result) >= MAX_RECENT_FILES:
                break
        return result

    def _save_recent_files(self) -> None:
        ctx = self._ctx
        if ctx is None or _is_private_mode():
            return
        try:
            _atomic_write_json(ctx.data_dir / RECENT_FILES_FILENAME, list(self._recent_files))
        except OSError:
            pass

    def get_recent_files(self) -> list[str]:
        with self._lock:
            return list(self._recent_files)

    def clear_recent_files(self) -> None:
        with self._lock:
            self._recent_files.clear()
        self._save_recent_files()
        self._notify_widget_recent_changed()

    def _record_recent_paths(self, paths: Sequence[str | Path]) -> None:
        if not paths:
            return
        with self._lock:
            updated = list(self._recent_files)
            for item in reversed(paths):
                norm = str(Path(item))
                if not norm.strip():
                    continue
                if norm in updated:
                    updated.remove(norm)
                updated.insert(0, norm)
            self._recent_files = updated[:MAX_RECENT_FILES]
        self._save_recent_files()
        self._notify_widget_recent_changed()

    def _notify_widget_recent_changed(self) -> None:
        widget = self._widget_ref
        if widget is not None and hasattr(widget, "refresh_recent_files"):
            try:
                widget.refresh_recent_files()
            except Exception:
                pass

    def _current_palette(self) -> dict[str, Any] | None:
        if callable(self._theme_getter):
            try:
                val = self._theme_getter()
                if isinstance(val, dict) and val:
                    return val
            except Exception:
                pass
        return None

    def _current_ameba_ipc(self) -> str | None:
        if callable(self._ameba_ipc_getter):
            try:
                val = self._ameba_ipc_getter()
                if val:
                    return str(val)
            except Exception:
                pass
        return None

    def open_paths(
        self,
        paths: Sequence[str | Path] | str | Path | None = None,
        *,
        palette: dict[str, Any] | None = None,
        locale: str | None = None,
        repo_root: Path | str | None = None,
    ) -> bool:
        """Open zero or more files/folders in GGU Viewer via Named Pipe IPC or non-blocking launch."""
        ctx = self._ctx
        if ctx is None:
            return False

        normalized_paths: list[str] = []
        if isinstance(paths, (str, Path)):
            cleaned = str(paths).strip()
            if cleaned:
                normalized_paths.append(str(Path(cleaned)))
        elif isinstance(paths, Iterable):
            for entry in paths:
                cleaned = str(entry).strip()
                if cleaned:
                    normalized_paths.append(str(Path(cleaned)))

        active_palette = palette if palette is not None else self._current_palette()
        theme_json = export_theme_json(ctx.data_dir, active_palette)
        active_locale = locale if locale is not None else _resolve_active_locale(ctx)
        magick_path = resolve_magick_binary(ctx)
        mpv_path = resolve_mpv_binary(ctx, repo_root=repo_root)
        ffmpeg_path = resolve_ffmpeg_binary(ctx, repo_root=repo_root)
        mutool_path = resolve_mutool_binary(ctx, repo_root=repo_root)
        pdfium_path = resolve_pdfium_binary(ctx, repo_root=repo_root)
        assimp_path = resolve_assimp_binary(ctx, repo_root=repo_root)
        blender_path = resolve_blender_binary()
        sevenz_path = resolve_sevenz_binary(ctx, repo_root=repo_root)
        ameba_ipc = self._current_ameba_ipc()

        payload = build_ipc_payload(
            normalized_paths,
            theme_json=theme_json,
            locale=active_locale,
            magick_path=magick_path,
            mpv_path=mpv_path,
            ffmpeg_path=ffmpeg_path,
            mutool_path=mutool_path,
            pdfium_path=pdfium_path,
            assimp_path=assimp_path,
            blender_path=blender_path,
            sevenz_path=sevenz_path,
            ameba_ipc=ameba_ipc,
        )
        pipe_name = get_viewer_pipe_name()

        if send_named_pipe_message(pipe_name, payload):
            self._record_recent_paths(normalized_paths)
            return True

        exe_path = resolve_viewer_binary(ctx, repo_root=repo_root)
        if exe_path is None:
            return False

        launch_viewer_process(
            exe_path,
            normalized_paths,
            theme_json=theme_json,
            locale=active_locale,
            magick_path=magick_path,
            mpv_path=mpv_path,
            ffmpeg_path=ffmpeg_path,
            mutool_path=mutool_path,
            pdfium_path=pdfium_path,
            assimp_path=assimp_path,
            blender_path=blender_path,
            sevenz_path=sevenz_path,
            ameba_ipc=ameba_ipc,
        )
        self._record_recent_paths(normalized_paths)
        return True

    def open_path(
        self,
        path: str | Path | None = None,
        *,
        palette: dict[str, Any] | None = None,
        locale: str | None = None,
        repo_root: Path | str | None = None,
    ) -> bool:
        """Open a single path (or launch empty viewer when invoked 0-arg via Ctrl+K)."""
        targets = [path] if path is not None and str(path).strip() else []
        return self.open_paths(targets, palette=palette, locale=locale, repo_root=repo_root)

    def launch_viewer(self) -> bool:
        """Launch GGU Viewer with current AMEBA theme and locale."""
        return self.open_paths([])

    def on_activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        with self._lock:
            self._recent_files = self._load_recent_files(ctx)

        ctx.commands.register(
            "file_viewer.launch",
            ctx.i18n.t("cmd_launch", "Launch GGU Viewer"),
            self.launch_viewer,
            subtitle="Open native GGU Viewer window",
        )
        ctx.commands.register(
            "file_viewer.open_path",
            ctx.i18n.t("cmd_open_path", "Open File in GGU Viewer"),
            self.open_path,
            subtitle="Open a file or folder in GGU Viewer",
        )
        ctx.commands.register(
            "file_viewer.open_paths",
            ctx.i18n.t("cmd_open_paths", "Open Files in GGU Viewer"),
            self.open_paths,
            subtitle="Open multiple files in GGU Viewer",
        )

    def create_widget(self, ctx: PluginContext) -> Any:
        widget = _create_launcher_widget(self, ctx)
        self._widget_ref = widget
        return widget

    def on_deactivate(self) -> None:
        widget = self._widget_ref
        self._widget_ref = None
        if widget is not None and hasattr(widget, "shutdown"):
            try:
                widget.shutdown()
            except Exception:
                pass
        self._ctx = None
        self._theme_getter = None
        self._ameba_ipc_getter = None


def _create_launcher_widget(plugin: Plugin, ctx: PluginContext) -> Any:
    """Lazily construct the PySide6 workspace tab widget (zero top-level Qt imports)."""
    from PySide6.QtCore import QSize, Qt, QThread, Signal
    from PySide6.QtWidgets import (
        QFileDialog,
        QFrame,
        QHBoxLayout,
        QLabel,
        QListWidget,
        QListWidgetItem,
        QPushButton,
        QVBoxLayout,
        QWidget,
    )
    from ggu_vdod.ui.qt.icons import themed_icon
    from ggu_vdod.ui.qt.widgets import detach_running_worker

    class _OptionalDepInstallWorker(QThread):
        finished_install = Signal(str, bool, str)

        def __init__(
            self,
            plugin_ctx: PluginContext,
            dep_id: str,
            parent: QWidget | None = None,
        ) -> None:
            super().__init__(parent)
            self._ctx = plugin_ctx
            self._dep_id = dep_id
            self._cancel_event = threading.Event()

        def cancel(self) -> None:
            self._cancel_event.set()

        def run(self) -> None:
            try:
                self._ctx.deps.ensure_optional(
                    self._dep_id,
                    cancel_event=self._cancel_event,
                )
            except Exception as exc:
                self.finished_install.emit(
                    self._dep_id, False, str(exc) or type(exc).__name__
                )
            else:
                self.finished_install.emit(self._dep_id, True, "")

    class _FileViewerLauncherWidget(QWidget):
        """Clean workspace tab launcher card for GGU Viewer (zero hardcoded hex colors)."""

        def __init__(self, bridge: Plugin, plugin_ctx: PluginContext) -> None:
            super().__init__()
            self.setObjectName("FileViewerWorkspace")
            self._plugin = bridge
            self._ctx = plugin_ctx
            self._install_workers: dict[str, _OptionalDepInstallWorker] = {}
            self._shutting_down = False
            self._build_ui()
            self.retranslate_ui()
            self.refresh_theme()
            self.refresh_status()
            self.refresh_recent_files()

        def _build_ui(self) -> None:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(20, 20, 20, 20)
            outer.setSpacing(14)

            # Hero launcher card
            self.launcher_card = QFrame(self)
            self.launcher_card.setObjectName("panel")
            card_lay = QVBoxLayout(self.launcher_card)
            card_lay.setContentsMargins(18, 16, 18, 16)
            card_lay.setSpacing(12)

            header_row = QHBoxLayout()
            header_row.setSpacing(10)
            title_col = QVBoxLayout()
            title_col.setContentsMargins(0, 0, 0, 0)
            title_col.setSpacing(4)

            self.title_label = QLabel(self.launcher_card)
            self.title_label.setObjectName("sectionTitle")
            self.subtitle_label = QLabel(self.launcher_card)
            self.subtitle_label.setObjectName("muted")
            self.subtitle_label.setWordWrap(True)
            title_col.addWidget(self.title_label)
            title_col.addWidget(self.subtitle_label)

            self.status_badge = QLabel(self.launcher_card)
            self.status_badge.setObjectName("muted")
            self.status_badge.setWordWrap(True)

            self.engines_status_label = QLabel(self.launcher_card)
            self.engines_status_label.setObjectName("muted")
            self.engines_status_label.setWordWrap(True)

            header_row.addLayout(title_col, 1)
            card_lay.addLayout(header_row)
            card_lay.addWidget(self.status_badge)
            card_lay.addWidget(self.engines_status_label)

            btn_row = QHBoxLayout()
            btn_row.setSpacing(8)

            self.launch_btn = QPushButton(self.launcher_card)
            self.launch_btn.setObjectName("primary")
            self.launch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.launch_btn.setIconSize(QSize(16, 16))
            self.launch_btn.clicked.connect(self._on_launch_clicked)

            self.open_files_btn = QPushButton(self.launcher_card)
            self.open_files_btn.setObjectName("FileViewerOpenFilesBtn")
            self.open_files_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.open_files_btn.setIconSize(QSize(16, 16))
            self.open_files_btn.clicked.connect(self._on_open_files_clicked)

            self.refresh_btn = QPushButton(self.launcher_card)
            self.refresh_btn.setObjectName("FileViewerRefreshBtn")
            self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.refresh_btn.setIconSize(QSize(15, 15))
            self.refresh_btn.clicked.connect(self.refresh_status)

            btn_row.addWidget(self.launch_btn, 0)
            btn_row.addWidget(self.open_files_btn, 0)
            btn_row.addWidget(self.refresh_btn, 0)
            btn_row.addStretch(1)
            card_lay.addLayout(btn_row)

            self.feedback_label = QLabel(self.launcher_card)
            self.feedback_label.setObjectName("muted")
            self.feedback_label.setWordWrap(True)
            self.feedback_label.hide()
            card_lay.addWidget(self.feedback_label)

            outer.addWidget(self.launcher_card, 0)

            # Optional ImageMagick Layer B banner
            self.magick_banner = QFrame(self)
            self.magick_banner.setObjectName("panel")
            magick_lay = QHBoxLayout(self.magick_banner)
            magick_lay.setContentsMargins(16, 12, 16, 12)
            magick_lay.setSpacing(12)

            self.magick_label = QLabel(self.magick_banner)
            self.magick_label.setWordWrap(True)
            self.magick_install_btn = QPushButton(self.magick_banner)
            self.magick_install_btn.setObjectName("primary")
            self.magick_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.magick_install_btn.clicked.connect(self._on_install_magick_clicked)

            magick_lay.addWidget(self.magick_label, 1)
            magick_lay.addWidget(self.magick_install_btn, 0)
            outer.addWidget(self.magick_banner, 0)

            # Optional Video Engine (libmpv) Layer B banner
            self.mpv_banner = QFrame(self)
            self.mpv_banner.setObjectName("panel")
            mpv_lay = QHBoxLayout(self.mpv_banner)
            mpv_lay.setContentsMargins(16, 12, 16, 12)
            mpv_lay.setSpacing(12)

            self.mpv_label = QLabel(self.mpv_banner)
            self.mpv_label.setWordWrap(True)
            self.mpv_install_btn = QPushButton(self.mpv_banner)
            self.mpv_install_btn.setObjectName("primary")
            self.mpv_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.mpv_install_btn.clicked.connect(self._on_install_mpv_clicked)

            mpv_lay.addWidget(self.mpv_label, 1)
            mpv_lay.addWidget(self.mpv_install_btn, 0)
            outer.addWidget(self.mpv_banner, 0)

            # Optional Document Engine (MuPDF) Layer B banner
            self.mupdf_banner = QFrame(self)
            self.mupdf_banner.setObjectName("panel")
            mupdf_lay = QHBoxLayout(self.mupdf_banner)
            mupdf_lay.setContentsMargins(16, 12, 16, 12)
            mupdf_lay.setSpacing(12)

            self.mupdf_label = QLabel(self.mupdf_banner)
            self.mupdf_label.setWordWrap(True)
            self.mupdf_install_btn = QPushButton(self.mupdf_banner)
            self.mupdf_install_btn.setObjectName("primary")
            self.mupdf_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.mupdf_install_btn.clicked.connect(self._on_install_mupdf_clicked)

            mupdf_lay.addWidget(self.mupdf_label, 1)
            mupdf_lay.addWidget(self.mupdf_install_btn, 0)
            outer.addWidget(self.mupdf_banner, 0)

            # Optional PDF Fast Engine (PDFium) Layer B banner
            self.pdfium_banner = QFrame(self)
            self.pdfium_banner.setObjectName("panel")
            pdfium_lay = QHBoxLayout(self.pdfium_banner)
            pdfium_lay.setContentsMargins(16, 12, 16, 12)
            pdfium_lay.setSpacing(12)

            self.pdfium_label = QLabel(self.pdfium_banner)
            self.pdfium_label.setWordWrap(True)
            self.pdfium_install_btn = QPushButton(self.pdfium_banner)
            self.pdfium_install_btn.setObjectName("primary")
            self.pdfium_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.pdfium_install_btn.clicked.connect(self._on_install_pdfium_clicked)

            pdfium_lay.addWidget(self.pdfium_label, 1)
            pdfium_lay.addWidget(self.pdfium_install_btn, 0)
            outer.addWidget(self.pdfium_banner, 0)

            # Optional 3D Extended Engine (Assimp) Layer B banner
            self.assimp_banner = QFrame(self)
            self.assimp_banner.setObjectName("panel")
            assimp_lay = QHBoxLayout(self.assimp_banner)
            assimp_lay.setContentsMargins(16, 12, 16, 12)
            assimp_lay.setSpacing(12)

            self.assimp_label = QLabel(self.assimp_banner)
            self.assimp_label.setWordWrap(True)
            self.assimp_install_btn = QPushButton(self.assimp_banner)
            self.assimp_install_btn.setObjectName("primary")
            self.assimp_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.assimp_install_btn.clicked.connect(self._on_install_assimp_clicked)

            assimp_lay.addWidget(self.assimp_label, 1)
            assimp_lay.addWidget(self.assimp_install_btn, 0)
            outer.addWidget(self.assimp_banner, 0)

            # Optional Archive Engine (7-Zip) Layer B banner
            self.sevenz_banner = QFrame(self)
            self.sevenz_banner.setObjectName("panel")
            sevenz_lay = QHBoxLayout(self.sevenz_banner)
            sevenz_lay.setContentsMargins(16, 12, 16, 12)
            sevenz_lay.setSpacing(12)

            self.sevenz_label = QLabel(self.sevenz_banner)
            self.sevenz_label.setWordWrap(True)
            self.sevenz_install_btn = QPushButton(self.sevenz_banner)
            self.sevenz_install_btn.setObjectName("primary")
            self.sevenz_install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.sevenz_install_btn.clicked.connect(self._on_install_sevenz_clicked)

            sevenz_lay.addWidget(self.sevenz_label, 1)
            sevenz_lay.addWidget(self.sevenz_install_btn, 0)
            outer.addWidget(self.sevenz_banner, 0)

            # Recent files card
            self.recent_card = QFrame(self)
            self.recent_card.setObjectName("panel")
            recent_lay = QVBoxLayout(self.recent_card)
            recent_lay.setContentsMargins(18, 14, 18, 14)
            recent_lay.setSpacing(10)

            recent_hdr = QHBoxLayout()
            self.recent_title_label = QLabel(self.recent_card)
            self.recent_title_label.setObjectName("sectionTitle")
            self.clear_recent_btn = QPushButton(self.recent_card)
            self.clear_recent_btn.setObjectName("FileViewerClearRecentBtn")
            self.clear_recent_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.clear_recent_btn.clicked.connect(self._plugin.clear_recent_files)
            recent_hdr.addWidget(self.recent_title_label, 1)
            recent_hdr.addWidget(self.clear_recent_btn, 0)
            recent_lay.addLayout(recent_hdr)

            self.recent_empty_label = QLabel(self.recent_card)
            self.recent_empty_label.setObjectName("muted")
            self.recent_empty_label.setWordWrap(True)
            recent_lay.addWidget(self.recent_empty_label)

            self.recent_list = QListWidget(self.recent_card)
            self.recent_list.setObjectName("FileViewerRecentList")
            self.recent_list.itemActivated.connect(self._on_recent_item_activated)
            recent_lay.addWidget(self.recent_list, 1)

            outer.addWidget(self.recent_card, 1)

        def _t(self, key: str, default: str) -> str:
            return self._ctx.i18n.t(key, default)

        def retranslate_ui(self) -> None:
            loc = _resolve_active_locale(self._ctx).lower().split("-", 1)[0]
            direction = (
                Qt.LayoutDirection.RightToLeft
                if loc in RTL_LANG_CODES
                else Qt.LayoutDirection.LeftToRight
            )
            self.setLayoutDirection(direction)
            self.title_label.setText(self._t("name", "GGU Viewer"))
            self.subtitle_label.setText(
                self._t(
                    "description",
                    "Fast GPU-accelerated native image, video, audio, document, data, spreadsheet, database, code, 3D model, archive, disk image, font, and photometric lighting viewer powered by GGU Viewer.",
                )
            )
            self.launch_btn.setText(self._t("btn_launch", "Launch GGU Viewer"))
            self.open_files_btn.setText(self._t("btn_open_files", "Open Files..."))
            self.refresh_btn.setText(self._t("btn_refresh", "Refresh"))
            self.recent_title_label.setText(self._t("recent_title", "Recent Files"))
            self.recent_empty_label.setText(
                self._t("recent_empty", "No files opened in GGU Viewer yet.")
            )
            self.clear_recent_btn.setText(self._t("btn_clear_recent", "Clear"))
            self.magick_label.setText(
                self._t(
                    "magick_banner",
                    "Install optional ImageMagick (Layer B) to enable PSD, RAW, EXR, HEIC, and SVG fallback decoding.",
                )
            )
            magick_worker = self._install_workers.get("imagemagick")
            if magick_worker is not None and magick_worker.isRunning():
                self.magick_install_btn.setText(
                    self._t("magick_installing", "Installing ImageMagick...")
                )
            else:
                self.magick_install_btn.setText(
                    self._t("magick_install_btn", "Install ImageMagick")
                )

            self.mpv_label.setText(
                self._t(
                    "mpv_banner",
                    "Install optional Video Engine (libmpv, Layer B) to enable hardware-accelerated video playback across MP4, MKV, WebM, MOV, AVI, and 20+ containers.",
                )
            )
            mpv_worker = self._install_workers.get("libmpv")
            if mpv_worker is not None and mpv_worker.isRunning():
                self.mpv_install_btn.setText(
                    self._t("mpv_installing", "Installing Video Engine (libmpv)...")
                )
            else:
                self.mpv_install_btn.setText(
                    self._t("mpv_install_btn", "Install Video Engine (libmpv)")
                )

            self.mupdf_label.setText(
                self._t(
                    "mupdf_banner",
                    "Install optional Document Engine (MuPDF, Layer B) to enable crisp PDF, EPUB, XPS, MOBI, FB2, and XHTML rendering with text search.",
                )
            )
            mupdf_worker = self._install_workers.get("mupdf")
            if mupdf_worker is not None and mupdf_worker.isRunning():
                self.mupdf_install_btn.setText(
                    self._t("mupdf_installing", "Installing Document Engine (MuPDF)...")
                )
            else:
                self.mupdf_install_btn.setText(
                    self._t("mupdf_install_btn", "Install Document Engine (MuPDF)")
                )

            self.pdfium_label.setText(
                self._t(
                    "pdfium_banner",
                    "Install optional PDF Fast Engine (PDFium, Layer B) for instant in-process Chromium-speed PDF rendering and text search.",
                )
            )
            pdfium_worker = self._install_workers.get("pdfium")
            if pdfium_worker is not None and pdfium_worker.isRunning():
                self.pdfium_install_btn.setText(
                    self._t("pdfium_installing", "Installing PDF Fast Engine (PDFium)...")
                )
            else:
                self.pdfium_install_btn.setText(
                    self._t("pdfium_install_btn", "Install PDF Fast Engine (PDFium)")
                )

            self.assimp_label.setText(
                self._t(
                    "assimp_banner",
                    "Install optional 3D Extended Engine (Assimp, Layer B) to enable DAE, KMZ, 3DS, WRL, X, BVH, LWO, MD3, MD5, SMD, ASE, AC, and NFF model decoding.",
                )
            )
            assimp_worker = self._install_workers.get("assimp")
            if assimp_worker is not None and assimp_worker.isRunning():
                self.assimp_install_btn.setText(
                    self._t("assimp_installing", "Installing 3D Extended Engine (Assimp)...")
                )
            else:
                self.assimp_install_btn.setText(
                    self._t("assimp_install_btn", "Install 3D Extended Engine (Assimp)")
                )

            self.sevenz_label.setText(
                self._t(
                    "sevenz_banner",
                    "Install optional Archive Engine (7-Zip, Layer B) to enable RAR, ISO, UDF, DMG, VHDX, VMDK, QCOW2, SquashFS, NTFS, EXT, APFS, and split-volume archives.",
                )
            )
            sevenz_worker = self._install_workers.get("7zip")
            if sevenz_worker is not None and sevenz_worker.isRunning():
                self.sevenz_install_btn.setText(
                    self._t("sevenz_installing", "Installing Archive Engine (7-Zip)...")
                )
            else:
                self.sevenz_install_btn.setText(
                    self._t("sevenz_install_btn", "Install Archive Engine (7-Zip)")
                )
            self.refresh_status()

        def refresh_theme(self, theme: dict[str, Any] | None = None) -> None:
            resolved = theme if isinstance(theme, dict) else _resolve_active_palette()
            try:
                self.launch_btn.setIcon(themed_icon("preview", theme=resolved, size=16))
                self.open_files_btn.setIcon(themed_icon("folder", theme=resolved, size=16))
                self.refresh_btn.setIcon(themed_icon("refresh", theme=resolved, size=15))
            except Exception:
                pass

        def refresh_status(self) -> None:
            exe = resolve_viewer_binary(self._ctx)
            if exe is not None:
                ready_text = self._t("status_ready", "GGU Viewer ready")
                self.status_badge.setText(f"{ready_text} — {exe}")
            else:
                self.status_badge.setText(
                    self._t(
                        "status_missing",
                        "GGU_Viewer.exe not found (build viewer-rs or set AMEBA_GGU_VIEWER_EXE)",
                    )
                )

            has_magick = resolve_magick_binary(self._ctx) is not None
            has_mpv = resolve_mpv_binary(self._ctx) is not None
            has_mupdf = resolve_mutool_binary(self._ctx) is not None
            has_pdfium = resolve_pdfium_binary(self._ctx) is not None
            has_assimp = resolve_assimp_binary(self._ctx) is not None
            has_sevenz = resolve_sevenz_binary(self._ctx) is not None
            self.magick_banner.setVisible(not has_magick)
            self.mpv_banner.setVisible(not has_mpv)
            self.mupdf_banner.setVisible(not has_mupdf)
            self.pdfium_banner.setVisible(not has_pdfium)
            self.assimp_banner.setVisible(not has_assimp)
            self.sevenz_banner.setVisible(not has_sevenz)
            installed_lbl = self._t("engine_installed", "Installed")
            missing_lbl = self._t("engine_missing", "Not installed")
            status_tmpl = self._t(
                "engines_status",
                "Optional engines — ImageMagick: {magick} | Video Engine (libmpv): {mpv} | Document Engine (MuPDF): {mupdf} | PDF Fast Engine (PDFium): {pdfium} | 3D Extended Engine (Assimp): {assimp} | Archive Engine (7-Zip): {sevenz}",
            )
            self.engines_status_label.setText(
                status_tmpl.format(
                    magick=installed_lbl if has_magick else missing_lbl,
                    mpv=installed_lbl if has_mpv else missing_lbl,
                    mupdf=installed_lbl if has_mupdf else missing_lbl,
                    pdfium=installed_lbl if has_pdfium else missing_lbl,
                    assimp=installed_lbl if has_assimp else missing_lbl,
                    sevenz=installed_lbl if has_sevenz else missing_lbl,
                )
            )

        def refresh_recent_files(self) -> None:
            recents = self._plugin.get_recent_files()
            self.recent_list.clear()
            for file_path in recents:
                item = QListWidgetItem(Path(file_path).name or file_path)
                item.setToolTip(file_path)
                item.setData(Qt.ItemDataRole.UserRole, file_path)
                self.recent_list.addItem(item)
            has_items = len(recents) > 0
            self.recent_list.setVisible(has_items)
            self.recent_empty_label.setVisible(not has_items)
            self.clear_recent_btn.setEnabled(has_items)

        def _on_launch_clicked(self) -> None:
            ok = self._plugin.launch_viewer()
            if not ok:
                self.feedback_label.setText(
                    self._t("launch_missing_notice", "GGU_Viewer.exe could not be located.")
                )
                self.feedback_label.show()
            else:
                self.feedback_label.hide()

        def _on_open_files_clicked(self) -> None:
            title = self._t("dialog_open_title", "Open Files in GGU Viewer")
            selected, _ = QFileDialog.getOpenFileNames(self, title)
            if not selected:
                return
            ok = self._plugin.open_paths(selected)
            if not ok:
                self.feedback_label.setText(
                    self._t("launch_missing_notice", "GGU_Viewer.exe could not be located.")
                )
                self.feedback_label.show()
            else:
                self.feedback_label.hide()

        def _on_recent_item_activated(self, item: QListWidgetItem) -> None:
            path = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
            if not path:
                return
            ok = self._plugin.open_path(path)
            if not ok:
                self.feedback_label.setText(
                    self._t("launch_missing_notice", "GGU_Viewer.exe could not be located.")
                )
                self.feedback_label.show()
            else:
                self.feedback_label.hide()

        def _start_optional_dep_install(self, dep_id: str) -> None:
            existing = self._install_workers.get(dep_id)
            if existing is not None and existing.isRunning():
                return
            if dep_id == "imagemagick":
                self.magick_install_btn.setEnabled(False)
                self.magick_install_btn.setText(
                    self._t("magick_installing", "Installing ImageMagick...")
                )
            elif dep_id == "libmpv":
                self.mpv_install_btn.setEnabled(False)
                self.mpv_install_btn.setText(
                    self._t("mpv_installing", "Installing Video Engine (libmpv)...")
                )
            elif dep_id == "mupdf":
                self.mupdf_install_btn.setEnabled(False)
                self.mupdf_install_btn.setText(
                    self._t("mupdf_installing", "Installing Document Engine (MuPDF)...")
                )
            elif dep_id == "pdfium":
                self.pdfium_install_btn.setEnabled(False)
                self.pdfium_install_btn.setText(
                    self._t("pdfium_installing", "Installing PDF Fast Engine (PDFium)...")
                )
            elif dep_id == "assimp":
                self.assimp_install_btn.setEnabled(False)
                self.assimp_install_btn.setText(
                    self._t("assimp_installing", "Installing 3D Extended Engine (Assimp)...")
                )
            elif dep_id == "7zip":
                self.sevenz_install_btn.setEnabled(False)
                self.sevenz_install_btn.setText(
                    self._t("sevenz_installing", "Installing Archive Engine (7-Zip)...")
                )
            self.feedback_label.hide()
            worker = _OptionalDepInstallWorker(self._ctx, dep_id, parent=self)
            worker.finished_install.connect(self._on_install_dep_finished)
            self._install_workers[dep_id] = worker
            worker.start()

        def _on_install_magick_clicked(self) -> None:
            self._start_optional_dep_install("imagemagick")

        def _on_install_mpv_clicked(self) -> None:
            self._start_optional_dep_install("libmpv")

        def _on_install_mupdf_clicked(self) -> None:
            self._start_optional_dep_install("mupdf")

        def _on_install_pdfium_clicked(self) -> None:
            self._start_optional_dep_install("pdfium")

        def _on_install_assimp_clicked(self) -> None:
            self._start_optional_dep_install("assimp")

        def _on_install_sevenz_clicked(self) -> None:
            self._start_optional_dep_install("7zip")

        def _on_install_dep_finished(self, dep_id: str, ok: bool, error_msg: str) -> None:
            worker = self._install_workers.pop(dep_id, None)
            if worker is not None:
                worker.deleteLater()
            if self._shutting_down:
                return
            if dep_id == "imagemagick":
                self.magick_install_btn.setEnabled(True)
                self.magick_install_btn.setText(
                    self._t("magick_install_btn", "Install ImageMagick")
                )
                if ok:
                    self.magick_banner.hide()
                    self.feedback_label.setText(
                        self._t("magick_installed", "ImageMagick installed and ready.")
                    )
                else:
                    tmpl = self._t("magick_failed", "Failed to install ImageMagick: {error}")
                    self.feedback_label.setText(tmpl.format(error=error_msg))
                self.feedback_label.show()
            elif dep_id == "libmpv":
                self.mpv_install_btn.setEnabled(True)
                self.mpv_install_btn.setText(
                    self._t("mpv_install_btn", "Install Video Engine (libmpv)")
                )
                if ok:
                    self.mpv_banner.hide()
                    self.feedback_label.setText(
                        self._t("mpv_installed", "Video Engine (libmpv) installed and ready.")
                    )
                else:
                    tmpl = self._t(
                        "mpv_failed", "Failed to install Video Engine (libmpv): {error}"
                    )
                    self.feedback_label.setText(tmpl.format(error=error_msg))
                self.feedback_label.show()
            elif dep_id == "mupdf":
                self.mupdf_install_btn.setEnabled(True)
                self.mupdf_install_btn.setText(
                    self._t("mupdf_install_btn", "Install Document Engine (MuPDF)")
                )
                if ok:
                    self.mupdf_banner.hide()
                    self.feedback_label.setText(
                        self._t("mupdf_installed", "Document Engine (MuPDF) installed and ready.")
                    )
                else:
                    tmpl = self._t(
                        "mupdf_failed", "Failed to install Document Engine (MuPDF): {error}"
                    )
                    self.feedback_label.setText(tmpl.format(error=error_msg))
                self.feedback_label.show()
            elif dep_id == "pdfium":
                self.pdfium_install_btn.setEnabled(True)
                self.pdfium_install_btn.setText(
                    self._t("pdfium_install_btn", "Install PDF Fast Engine (PDFium)")
                )
                if ok:
                    self.pdfium_banner.hide()
                    self.feedback_label.setText(
                        self._t("pdfium_installed", "PDF Fast Engine (PDFium) installed and ready.")
                    )
                else:
                    tmpl = self._t(
                        "pdfium_failed", "Failed to install PDF Fast Engine (PDFium): {error}"
                    )
                    self.feedback_label.setText(tmpl.format(error=error_msg))
                self.feedback_label.show()
            elif dep_id == "assimp":
                self.assimp_install_btn.setEnabled(True)
                self.assimp_install_btn.setText(
                    self._t("assimp_install_btn", "Install 3D Extended Engine (Assimp)")
                )
                if ok:
                    self.assimp_banner.hide()
                    self.feedback_label.setText(
                        self._t("assimp_installed", "3D Extended Engine (Assimp) installed and ready.")
                    )
                else:
                    tmpl = self._t(
                        "assimp_failed", "Failed to install 3D Extended Engine (Assimp): {error}"
                    )
                    self.feedback_label.setText(tmpl.format(error=error_msg))
                self.feedback_label.show()
            elif dep_id == "7zip":
                self.sevenz_install_btn.setEnabled(True)
                self.sevenz_install_btn.setText(
                    self._t("sevenz_install_btn", "Install Archive Engine (7-Zip)")
                )
                if ok:
                    self.sevenz_banner.hide()
                    self.feedback_label.setText(
                        self._t("sevenz_installed", "Archive Engine (7-Zip) installed and ready.")
                    )
                else:
                    tmpl = self._t(
                        "sevenz_failed", "Failed to install Archive Engine (7-Zip): {error}"
                    )
                    self.feedback_label.setText(tmpl.format(error=error_msg))
                self.feedback_label.show()
            self.refresh_status()

        def shutdown(self) -> None:
            self._shutting_down = True
            workers = list(self._install_workers.values())
            self._install_workers.clear()
            for worker in workers:
                try:
                    worker.cancel()
                except Exception:
                    pass
                detach_running_worker(worker, grace_ms=150)

    return _FileViewerLauncherWidget(plugin, ctx)
