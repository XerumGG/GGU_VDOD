"""Filesystem locations used by the application."""

import os
import re
import sys

from ..core.constants import APP_NAME

_ACTIVE_CONFIG_DIR: str | None = None
_ACTIVE_PROFILE: str = ""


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


def get_default_ffmpeg_dir():
    """Return the FFmpeg & FFprobe directory, searching bundled/repo/PATH locations."""
    ffmpeg_bin = _exe_name("ffmpeg")
    ffprobe_bin = _exe_name("ffprobe")

    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(sys.executable)
        meipass = getattr(sys, "_MEIPASS", exe_dir)
        for folder in [
            os.path.join(exe_dir, "ffmpeg"),
            exe_dir,
            os.path.join(meipass, "ffmpeg"),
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
    import shutil
    ffmpeg_on_path = shutil.which("ffmpeg")
    if ffmpeg_on_path:
        path_dir = os.path.dirname(os.path.abspath(ffmpeg_on_path))
        if os.path.exists(os.path.join(path_dir, ffmpeg_bin)):
            return path_dir
    # Fallback: return the expected repo-relative directory even if it doesn't
    # exist yet — callers check for existence before using it.
    return repo_ffmpeg


def get_default_ffmpeg_path():
    """Return default FFmpeg binary path, searching bundled/repo/PATH locations."""
    ffmpeg_bin = _exe_name("ffmpeg")
    dir_path = get_default_ffmpeg_dir()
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


def get_default_ffprobe_path():
    """Return default FFprobe binary path, searching bundled/repo/PATH locations."""
    ffprobe_bin = _exe_name("ffprobe")
    dir_path = get_default_ffmpeg_dir()
    exe = os.path.join(dir_path, ffprobe_bin)
    if os.path.exists(exe):
        return exe
    return os.path.join(get_app_dir(), "ffmpeg", ffprobe_bin)


def get_default_qjs_path():
    """Return default QuickJS binary path for solving YouTube JavaScript challenges."""
    qjs_bin = _exe_name("qjs")
    app_root = get_app_dir()
    for folder in [
        get_default_ffmpeg_dir(),
        os.path.join(app_root, "ffmpeg"),
        os.path.join(app_root, "bin"),
    ]:
        if folder and os.path.isdir(folder):
            exe = os.path.join(folder, qjs_bin)
            if os.path.exists(exe):
                return exe
    import shutil
    return shutil.which("qjs") or shutil.which("quickjs")


CONFIG_DIR = get_config_dir()
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
