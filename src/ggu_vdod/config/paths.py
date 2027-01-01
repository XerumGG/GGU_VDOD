"""Filesystem locations used by the application."""

import os
from pathlib import Path
import re
import shutil
import sys

from ..core.constants import APP_NAME

_ACTIVE_CONFIG_DIR: str | None = None
_ACTIVE_PROFILE: str = ""
_ACTIVE_DEP_MANAGER = None


def _sanitize_profile_name(profile: str | None) -> str:
    """Restrict profile names to safe alphanumeric, underscore, and hyphen chars."""
    if profile is None:
        return ""
    raw = str(profile).strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw)
    if not re.search(r"[A-Za-z0-9]", cleaned):
        return ""
    if re.search(r"[^A-Za-z0-9_-]", raw):
        cleaned = cleaned.strip("_")
    return cleaned[:128]


def _base_config_dir() -> str:
    if sys.platform == "win32":
        return os.getenv("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support")
    return os.getenv("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")


def _sync_config_globals() -> str:
    global CONFIG_DIR, CONFIG_FILE
    resolved = get_config_dir()
    CONFIG_DIR = resolved
    CONFIG_FILE = os.path.join(resolved, "config.json")
    return resolved


def set_active_config_dir(path: str | None) -> str:
    """Set an explicit configuration directory override, or reset when None/empty."""
    global _ACTIVE_CONFIG_DIR
    if path is None:
        _ACTIVE_CONFIG_DIR = None
    else:
        raw = os.fspath(path).strip()
        _ACTIVE_CONFIG_DIR = os.path.abspath(os.path.expanduser(raw)) if raw else None
    return _sync_config_globals()


def get_active_config_dir_override() -> str | None:
    """Return the explicit config directory override set via ``set_active_config_dir``, if any."""
    return _ACTIVE_CONFIG_DIR


def set_active_profile(profile: str | None) -> str:
    """Set the active profile name (sanitized), or reset to default when None/empty."""
    global _ACTIVE_PROFILE
    _ACTIVE_PROFILE = _sanitize_profile_name(profile)
    _sync_config_globals()
    return _ACTIVE_PROFILE


def get_active_profile() -> str:
    """Return the active sanitized profile name, or '' for the default profile."""
    return _ACTIVE_PROFILE


def get_config_dir():
    """Return a per-user configuration directory on the current OS."""
    if _ACTIVE_CONFIG_DIR:
        return _ACTIVE_CONFIG_DIR
    base_app_dir = os.path.join(_base_config_dir(), APP_NAME)
    if _ACTIVE_PROFILE:
        return os.path.join(base_app_dir, "profiles", _ACTIVE_PROFILE)
    return base_app_dir


def get_cache_dir():
    """Return the persistent application cache directory under the active config dir."""
    return os.path.join(get_config_dir(), "cache")


def get_default_output_dir():
    """Choose a writable, conventional downloads folder."""
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    if os.path.isdir(downloads):
        return os.path.join(downloads, APP_NAME)
    return os.path.join(os.path.expanduser("~"), APP_NAME)


def get_app_dir():
    """Return the executable directory, or the repository root in source mode."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


def _exe_name(stem: str) -> str:
    """Return the platform-appropriate executable name (.exe on Windows only)."""
    return f"{stem}.exe" if sys.platform == "win32" else stem


def set_active_dep_manager(dep_manager) -> None:
    """Bind the active Layer B ``DependencyManager`` used for managed binary lookup."""
    global _ACTIVE_DEP_MANAGER
    _ACTIVE_DEP_MANAGER = dep_manager


def get_active_dep_manager():
    """Return the currently bound ``DependencyManager``, or ``None`` if unset."""
    return _ACTIVE_DEP_MANAGER


def _resolve_dep_manager_for_lookup(dep_manager=None):
    if dep_manager is not None:
        return dep_manager
    if _ACTIVE_DEP_MANAGER is not None:
        return _ACTIVE_DEP_MANAGER
    env_deps = os.environ.get("AMEBA_DEPS_DIR", "").strip()
    if env_deps:
        try:
            from ..core.deps.manager import DependencyManager

            return DependencyManager(base_dir=Path(env_deps))
        except Exception:
            return None
    if _ACTIVE_CONFIG_DIR:
        try:
            from ..core.deps.manager import DependencyManager

            override_deps = Path(_ACTIVE_CONFIG_DIR) / "deps"
            if (override_deps / "deps_state.json").is_file():
                return DependencyManager(base_dir=override_deps)
        except Exception:
            pass
        return None
    try:
        from ..core.deps.manager import DependencyManager, _default_base_dir

        default_dir = _default_base_dir()
        if (default_dir / "deps_state.json").is_file():
            return DependencyManager(base_dir=default_dir)
    except Exception:
        pass
    return None


def get_managed_binary_path(
    dep_id: str,
    binary_name: str | None = None,
    *,
    dep_manager=None,
) -> str | None:
    """Look up a Layer B managed binary via ``DependencyManager.get_binary()`` first."""
    mgr = _resolve_dep_manager_for_lookup(dep_manager)
    if mgr is None:
        return None
    try:
        resolved = mgr.get_binary(dep_id, binary_name=binary_name)
    except Exception:
        return None
    if resolved is not None:
        path_str = str(resolved)
        if os.path.exists(path_str):
            return path_str
    return None


def _find_bundled_bin(stem: str) -> str | None:
    """Search bundled ``bin/`` folders (frozen or repo) for *stem* executable."""
    bin_name = _exe_name(stem)
    candidates: list[str] = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        meipass = getattr(sys, "_MEIPASS", exe_dir)
        candidates.extend([
            os.path.join(exe_dir, "bin", bin_name),
            os.path.join(meipass, "bin", bin_name),
        ])
    app_root = get_app_dir()
    candidates.append(os.path.join(app_root, "bin", bin_name))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def get_default_ffmpeg_dir(dep_manager=None):
    """Return the FFmpeg & FFprobe directory, checking DependencyManager first then bundled/repo/PATH."""
    managed = (
        get_managed_binary_path("ffmpeg", "ffmpeg", dep_manager=dep_manager)
        or get_managed_binary_path("ffmpeg", "ffprobe", dep_manager=dep_manager)
    )
    if managed:
        return os.path.dirname(os.path.abspath(managed))

    ffmpeg_bin = _exe_name("ffmpeg")
    ffprobe_bin = _exe_name("ffprobe")

    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        meipass = getattr(sys, "_MEIPASS", exe_dir)
        for folder in [
            os.path.join(exe_dir, "ffmpeg"),
            os.path.join(exe_dir, "bin"),
            exe_dir,
            os.path.join(meipass, "ffmpeg"),
            os.path.join(meipass, "bin"),
            meipass,
        ]:
            if os.path.isdir(folder) and (
                os.path.exists(os.path.join(folder, ffmpeg_bin))
                or os.path.exists(os.path.join(folder, ffprobe_bin))
            ):
                return folder

    # Check relative to the repository / app root (portable).
    repo_ffmpeg = os.path.join(get_app_dir(), "ffmpeg")
    if os.path.isdir(repo_ffmpeg) and os.path.exists(os.path.join(repo_ffmpeg, ffmpeg_bin)):
        return repo_ffmpeg
    repo_bin = os.path.join(get_app_dir(), "bin")
    if os.path.isdir(repo_bin) and os.path.exists(os.path.join(repo_bin, ffmpeg_bin)):
        return repo_bin
    ffmpeg_on_path = shutil.which("ffmpeg")
    if ffmpeg_on_path:
        path_dir = os.path.dirname(os.path.abspath(ffmpeg_on_path))
        if os.path.exists(os.path.join(path_dir, ffmpeg_bin)):
            return path_dir
    # Fallback: return the expected repo-relative directory even if it doesn't
    # exist yet — callers check for existence before using it.
    return repo_ffmpeg


def get_default_ffmpeg_path(dep_manager=None):
    """Return default FFmpeg binary path: DependencyManager first, then bundled/repo/PATH."""
    managed = get_managed_binary_path("ffmpeg", "ffmpeg", dep_manager=dep_manager)
    if managed:
        return managed

    ffmpeg_bin = _exe_name("ffmpeg")
    dir_path = get_default_ffmpeg_dir(dep_manager=dep_manager)
    exe = os.path.join(dir_path, ffmpeg_bin)
    if os.path.exists(exe):
        return exe

    try:
        import imageio_ffmpeg
        imageio_exe = imageio_ffmpeg.get_ffmpeg_exe()
        if imageio_exe and os.path.exists(imageio_exe):
            return imageio_exe
    except Exception:
        pass

    # Return the expected repo-relative path as a last resort.
    return os.path.join(get_app_dir(), "ffmpeg", ffmpeg_bin)


def get_default_ffprobe_path(dep_manager=None):
    """Return default FFprobe binary path: DependencyManager first, then bundled/repo/PATH."""
    managed = get_managed_binary_path("ffmpeg", "ffprobe", dep_manager=dep_manager)
    if managed:
        return managed

    ffprobe_bin = _exe_name("ffprobe")
    dir_path = get_default_ffmpeg_dir(dep_manager=dep_manager)
    exe = os.path.join(dir_path, ffprobe_bin)
    if os.path.exists(exe):
        return exe
    return os.path.join(get_app_dir(), "ffmpeg", ffprobe_bin)


def get_default_qjs_path(dep_manager=None):
    """Return default QuickJS binary path: DependencyManager first, then bundled/repo/PATH."""
    managed = get_managed_binary_path("qjs", "qjs", dep_manager=dep_manager)
    if managed:
        return managed

    qjs_bin = _exe_name("qjs")
    app_root = get_app_dir()
    for folder in [
        get_default_ffmpeg_dir(dep_manager=dep_manager),
        os.path.join(app_root, "ffmpeg"),
        os.path.join(app_root, "bin"),
    ]:
        if folder and os.path.isdir(folder):
            exe = os.path.join(folder, qjs_bin)
            if os.path.exists(exe):
                return exe
    return shutil.which("qjs") or shutil.which("quickjs")


def get_default_yt_dlp_path(dep_manager=None) -> str | None:
    """Return yt-dlp executable path: DependencyManager first, then bundled bin/ or PATH."""
    managed = get_managed_binary_path("yt-dlp", "yt-dlp", dep_manager=dep_manager)
    if managed:
        return managed
    bundled = _find_bundled_bin("yt-dlp")
    if bundled:
        return bundled
    return shutil.which("yt-dlp")


def get_default_gallery_dl_path(dep_manager=None) -> str | None:
    """Return gallery-dl executable path: DependencyManager first, then bundled bin/ or PATH."""
    managed = get_managed_binary_path("gallery-dl", "gallery-dl", dep_manager=dep_manager)
    if managed:
        return managed
    bundled = _find_bundled_bin("gallery-dl")
    if bundled:
        return bundled
    return shutil.which("gallery-dl")


def get_default_pandoc_path(dep_manager=None) -> str | None:
    """Return Pandoc executable path: DependencyManager first, then bundled bin/ or PATH."""
    managed = get_managed_binary_path("pandoc", "pandoc", dep_manager=dep_manager)
    if managed:
        return managed
    bundled = _find_bundled_bin("pandoc")
    if bundled:
        return bundled
    return shutil.which("pandoc")


def get_default_typst_path(dep_manager=None) -> str | None:
    """Return Typst executable path: DependencyManager first, then bundled bin/ or PATH."""
    managed = get_managed_binary_path("typst", "typst", dep_manager=dep_manager)
    if managed:
        return managed
    bundled = _find_bundled_bin("typst")
    if bundled:
        return bundled
    return shutil.which("typst")


CONFIG_DIR = get_config_dir()
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
