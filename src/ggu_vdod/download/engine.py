"""Headless download engine: yt-dlp orchestration without any UI imports.

The UI submits a list of URLs plus a settings dict; the engine reports back
through plain callables (log/status/progress/error/item events). This keeps
the download pipeline testable and reusable without a running Qt loop.
"""

import concurrent.futures
import contextlib
import inspect
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sys
import threading
import time
import urllib.parse
import uuid

os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("PYTHONUTF8", "1")

from ..auth.sanitizer import sanitize_log_text
from ..config.manager import (
    _coerce_bool,
    normalize_sponsorblock_categories,
    normalize_sponsorblock_mode,
)
from ..config.paths import (
    get_default_ffmpeg_dir, get_default_ffmpeg_path,
    get_default_output_dir, get_default_qjs_path,
)
from ..conversion import options as conversion_options
from ..conversion.options import (
    CONTAINER_SUPPORTED_VIDEO_CODECS,
    FFmpegCustomAudioConvertPP, FFmpegCustomReencodePP, _extract_sidecar_stem,
    audio_conversion_args, clean_video_sidecars, output_template, valid_bitrate,
    video_conversion_args,
)
from ..core.archive_db import (
    ArchiveDB,
    ArchivedRecord,
    build_media_key,
    evaluate_duplicate_policy,
)
from ..core.constants import (
    AUDIO_FORMAT_EXTENSIONS, CHAPTER_OUTPUT_TEMPLATE,
    DEFAULT_SPONSORBLOCK_CATEGORIES, HEIGHT_MAP, MAX_RETRIES,
    RETRY_WAIT_SECONDS, VIDEO_FORMAT_EXTENSIONS,
)
from ..core.formatting import format_bytes, format_rate
from ..core.pacing import (
    DomainPacer,
    get_domain_pacer,
    is_rate_limit_error as pacer_is_rate_limit_error,
    normalize_batch_pacing,
    normalize_domain,
)
from ..core.playlist_filter import is_short_entry, normalize_shorts_filter
from ..services import network as network_service
from ..services.errors import classify_error
from ..services.network import (
    explain_download_error, looks_like_bot_check, looks_like_connection_error,
    looks_like_cookie_database_error, looks_like_subtitle_rate_limit,
)
from .model import DownloadJob, JobStatus, make_job

logger = logging.getLogger(__name__)


class _DefaultDownloadCachePolicy:
    @staticmethod
    def is_private() -> bool:
        return False

    @staticmethod
    def get_temp_dir(prefix: str = "ggu_") -> Path:
        from ..config.paths import get_config_dir

        d = Path(get_config_dir()) / "cache" / "tmp"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def should_persist_history() -> bool:
        return True


try:
    from ..core.cache_policy import get_cache_policy
except ImportError:
    def get_cache_policy():  # type: ignore[misc]
        try:
            from ..core.cache_policy import get_cache_policy as _real_get_cache_policy

            return _real_get_cache_policy()
        except ImportError:
            return _DefaultDownloadCachePolicy()


def build_ytdlp_cli_flags(policy=None) -> list[str]:
    """Return mode-specific yt-dlp CLI flags (e.g. ``--no-cache-dir`` in Private Mode)."""
    active_policy = policy if policy is not None else get_cache_policy()
    if active_policy.is_private():
        return ["--no-cache-dir"]
    return []


def apply_cache_policy_ytdlp_opts(ydl_opts: dict, policy=None) -> dict:
    """Apply CachePolicyManager constraints (``cachedir=False`` in Private Mode) onto ``ydl_opts``."""
    active_policy = policy if policy is not None else get_cache_policy()
    if active_policy.is_private():
        ydl_opts["cachedir"] = False
    return ydl_opts


def _stage_cookiefile_for_policy(cookies_file: str, policy=None) -> str:
    """Route cookie file staging into ``get_temp_dir()`` during Private Mode."""
    active_policy = policy if policy is not None else get_cache_policy()
    if not cookies_file or not os.path.exists(cookies_file):
        return cookies_file
    if not active_policy.is_private():
        return cookies_file
    try:
        cookie_tmp_dir = Path(active_policy.get_temp_dir("ggu_cookies_"))
        cookie_tmp_dir.mkdir(parents=True, exist_ok=True)
        staged = cookie_tmp_dir / f"cookies_{os.getpid()}_{uuid.uuid4().hex[:8]}.txt"
        shutil.copy2(cookies_file, staged)
        return str(staged)
    except OSError as exc:
        logger.debug("Failed staging private cookie file: %s", exc)
        return cookies_file


class DownloadCancelled(Exception):
    """Raised from a progress hook to stop the active yt-dlp operation."""


class _JobPaused(Exception):
    """Raised from a progress hook to pause an active yt-dlp download without deleting partials."""


_MIN_WORKER_RATELIMIT_BYTES = 32 * 1024
_PER_DOMAIN_CONCURRENCY_CAP = 2


def compute_worker_ratelimit(speed_limit_kbps: int, active_worker_count: int) -> int | None:
    """Compute per-worker yt-dlp ``ratelimit`` in bytes/sec from a global KB/s cap."""
    if isinstance(speed_limit_kbps, bool):
        return None
    try:
        kbps = int(speed_limit_kbps or 0)
    except (TypeError, ValueError):
        return None
    if kbps <= 0:
        return None
    try:
        workers = max(1, int(active_worker_count or 1))
    except (TypeError, ValueError):
        workers = 1
    return max(_MIN_WORKER_RATELIMIT_BYTES, (kbps * 1024) // workers)


def _extract_domain_key(url: str) -> str:
    """Extract a normalized per-host key for domain concurrency and pacing."""
    host = normalize_domain(url)
    return "__unknown__" if host == "unknown" else host


_MP4_YEAR_METADATA_EXTS = frozenset({"mp4", "m4v", "mov"})

_VIDEO_CODEC_FORMAT_SORT_FALLBACK: dict[str, str] = {
    "H.264": "codec:h264:vp9:av01",
    "H.265": "codec:h265:h264:vp9:av01",
    "VP9": "codec:vp9:av01:h264",
    "AV1": "codec:av01:vp9:h264",
}


def _resolve_video_format_sort(
    settings: dict,
    *,
    target_ext: str,
    force_reencode: bool,
    base_sort: list[str],
) -> list[str]:
    """Resolve yt-dlp ``format_sort`` with stream-select-first codec preference.

    When ``force_reencode=False`` and the user picks a target ``video_codec``
    (``H.264``, ``H.265``, ``VP9``, ``AV1``) without resolution-scale, FPS, or
    video-bitrate overrides, prepend that codec to ``format_sort`` so yt-dlp
    selects the matching native stream directly.
    """
    codec_name = str(settings.get("video_codec", "Auto") or "Auto")
    resolution = str(settings.get("conversion_resolution", "Source") or "Source")
    frame_rate = str(settings.get("frame_rate", "Source") or "Source")
    video_bitrate = str(settings.get("video_bitrate") or "")

    helper = getattr(conversion_options, "build_codec_format_sort", None)
    if callable(helper):
        return list(
            helper(
                codec_name,
                force_reencode=force_reencode,
                conversion_resolution=resolution,
                frame_rate=frame_rate,
                video_bitrate=video_bitrate,
                target_ext=target_ext,
                base_sort=base_sort,
            )
        )

    if (
        force_reencode
        or codec_name not in _VIDEO_CODEC_FORMAT_SORT_FALLBACK
        or resolution != "Source"
        or frame_rate != "Source"
        or bool(valid_bitrate(video_bitrate))
    ):
        return list(base_sort)

    ext_key = str(target_ext or "").strip().lower().lstrip(".")
    supported = CONTAINER_SUPPORTED_VIDEO_CODECS.get(ext_key)
    if supported is not None and codec_name not in supported:
        return list(base_sort)

    codec_pref = _VIDEO_CODEC_FORMAT_SORT_FALLBACK[codec_name]
    cleaned = [item for item in base_sort if not str(item).startswith("codec:")]
    return [codec_pref, *cleaned]


def _build_reencode_pp_kwargs(
    pp_cls,
    *,
    trim_args: list[str],
    force_reencode: bool,
    video_codec: str,
    settings: dict,
    device_id=None,
    ffmpeg_path: str = "",
) -> dict:
    """Build keyword arguments supported by ``FFmpegCustomReencodePP`` (or test doubles)."""
    candidates: dict = {}
    if trim_args:
        candidates["trim_args"] = trim_args
    candidates["force_reencode"] = bool(force_reencode)
    candidates["video_codec"] = str(video_codec or "Auto")
    candidates["settings"] = dict(settings or {})
    if device_id is not None:
        candidates["device_id"] = device_id
    if ffmpeg_path:
        candidates["ffmpeg_path"] = ffmpeg_path

    target_callable = pp_cls
    side_effect = getattr(pp_cls, "side_effect", None)
    if callable(side_effect) and not isinstance(side_effect, type):
        target_callable = side_effect

    try:
        sig = inspect.signature(target_callable)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw:
            return candidates
        return {k: v for k, v in candidates.items() if k in params}
    except (ValueError, TypeError):
        return {"trim_args": trim_args} if trim_args else {}


def _build_mp4_year_metadata_pp(ydl):
    """Build a yt-dlp MetadataParserPP that normalizes MP4 date metadata to 4-digit YYYY.

    Windows Media Player overflows 8-digit ``YYYYMMDD`` dates written into the
    MP4 ``©day`` atom (e.g. ``20250423 & 0xFFFF == 65431``). Writing a 4-digit
    year into ``meta_date`` instructs ``FFmpegMetadataPP`` to emit
    ``-metadata date=YYYY`` while preserving full ``upload_date`` elsewhere.
    """
    try:
        from yt_dlp.postprocessor.metadataparser import MetadataParserPP
    except ImportError:
        return None
    return MetadataParserPP(
        ydl,
        [
            (MetadataParserPP.Actions.INTERPRET, "upload_date", r"^(?P<meta_date>\d{4})"),
            (MetadataParserPP.Actions.REPLACE, "meta_date", r"^(\d{4}).*$", r"\1"),
        ],
    )


def _attach_mp4_year_metadata_normalizer(ydl, target_ext: str) -> bool:
    """Insert 4-digit year metadata normalization right before ``FFmpegMetadataPP`` for MP4/M4V/MOV."""
    ext = str(target_ext or "").strip().lower().lstrip(".")
    if ext not in _MP4_YEAR_METADATA_EXTS:
        return False
    pps_map = getattr(ydl, "_pps", None)
    if not isinstance(pps_map, dict):
        return False
    post_pps = pps_map.get("post_process")
    if not isinstance(post_pps, list):
        return False
    meta_idx = next(
        (
            i for i, pp in enumerate(post_pps)
            if type(pp).__name__ == "FFmpegMetadataPP" or getattr(pp, "PP_NAME", "") == "Metadata"
        ),
        None,
    )
    if meta_idx is None:
        return False
    if any(getattr(pp, "_ggu_mp4_year_normalizer", False) for pp in post_pps):
        return True
    parser_pp = _build_mp4_year_metadata_pp(ydl)
    if parser_pp is None:
        return False
    parser_pp._ggu_mp4_year_normalizer = True
    post_pps.insert(meta_idx, parser_pp)
    return True


def _resolve_target_ext(output_format, *, is_audio: bool) -> str:
    """Resolve UI output format label (e.g. 'MP4', 'WebM', 'Opus') to a lowercase extension."""
    raw = str(output_format or "").strip()
    if not raw:
        return ""
    table = AUDIO_FORMAT_EXTENSIONS if is_audio else VIDEO_FORMAT_EXTENSIONS
    ext = table.get(raw) or table.get(raw.upper())
    if ext:
        return ext.lower()
    upper = raw.upper()
    for key, val in table.items():
        if key.upper() == upper:
            return val.lower()
    return ""


def _estimate_playlist_item_count(info) -> int:
    """Return the item count of a yt-dlp playlist info dict without consuming generators."""
    if not isinstance(info, dict) or info.get("_type") != "playlist":
        return 0
    for key in ("playlist_count", "n_entries"):
        raw = info.get(key)
        if raw is not None and not isinstance(raw, bool):
            try:
                val = int(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
    entries = info.get("entries")
    if isinstance(entries, (list, tuple)):
        return len(entries)
    return 0


_TRACKED_FFMPEG_PIDS: set[int] = set()
_TRACKED_FFMPEG_JOBS: dict[int, str] = {}
_TRACKED_PIDS_LOCK = threading.Lock()
_ACTIVE_JOB_ID_TLS = threading.local()
_YTDLP_POPEN_HOOK_LOCK = threading.Lock()
_YTDLP_POPEN_HOOK_STATE: dict[str, object] = {
    "depth": 0,
    "cls": None,
    "orig_init": None,
    "orig_wait": None,
    "orig_communicate": None,
    "orig_poll": None,
    "orig_exit": None,
}
_CREDENTIAL_AUTH_MODES = frozenset({"credentials", "credential", "password", "basic", "local_test"})
_NON_CREDENTIAL_COOKIE_MODES = frozenset({"browser_cookie", "imported_cookies", "cookies", "cookie", "cookie_only"})
_RATE_LIMIT_HINTS = ("429", "too many requests", "rate limit", "ratelimit")


def register_ffmpeg_pid(pid: int, job_id: str | None = None) -> None:
    """Register an ffmpeg/ffprobe child PID for fast cleanup on cancellation."""
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        resolved_job = job_id if job_id is not None else getattr(_ACTIVE_JOB_ID_TLS, "job_id", None)
        with _TRACKED_PIDS_LOCK:
            _TRACKED_FFMPEG_PIDS.add(pid)
            if resolved_job:
                _TRACKED_FFMPEG_JOBS[pid] = str(resolved_job)


def unregister_ffmpeg_pid(pid: int) -> None:
    """Unregister a finished ffmpeg/ffprobe child PID."""
    with _TRACKED_PIDS_LOCK:
        _TRACKED_FFMPEG_PIDS.discard(pid)
        _TRACKED_FFMPEG_JOBS.pop(pid, None)


def _clear_job_ffmpeg_pids(job_id: str | None) -> None:
    """Discard any tracked PID associations left behind by a finished job."""
    if not job_id:
        return
    key = str(job_id)
    with _TRACKED_PIDS_LOCK:
        stale = [pid for pid, jid in _TRACKED_FFMPEG_JOBS.items() if jid == key]
        for pid in stale:
            _TRACKED_FFMPEG_JOBS.pop(pid, None)
            _TRACKED_FFMPEG_PIDS.discard(pid)


def _extract_cmd_basename(args) -> str:
    """Return lowercase executable basename from subprocess args (list or command string)."""
    cmd0 = ""
    if isinstance(args, (list, tuple)):
        cmd0 = os.fspath(args[0]) if args else ""
    elif isinstance(args, os.PathLike):
        cmd0 = os.fspath(args)
    elif isinstance(args, str):
        text = args.strip()
        if text:
            try:
                parts = shlex.split(text, posix=(sys.platform != "win32"))
                cmd0 = parts[0] if parts else ""
            except ValueError:
                cmd0 = text.split()[0]
    if not cmd0:
        return ""
    return os.path.basename(cmd0).strip("'\"").lower()


def _is_ffmpeg_or_ffprobe_args(args) -> bool:
    """Return True when subprocess args invoke ffmpeg or ffprobe."""
    exe = _extract_cmd_basename(args)
    return exe in ("ffmpeg", "ffmpeg.exe", "ffprobe", "ffprobe.exe")


@contextlib.contextmanager
def _track_ytdlp_ffmpeg_processes(yt_dlp_mod, job_id: str, cancel_check=None):
    """Track ffmpeg/ffprobe child PIDs spawned via yt_dlp.utils.Popen for this job."""
    prev_job_id = getattr(_ACTIVE_JOB_ID_TLS, "job_id", None)
    _ACTIVE_JOB_ID_TLS.job_id = job_id

    popen_cls = getattr(getattr(yt_dlp_mod, "utils", None), "Popen", None)
    hooked = False
    if isinstance(popen_cls, type) and hasattr(popen_cls, "__init__"):
        with _YTDLP_POPEN_HOOK_LOCK:
            if _YTDLP_POPEN_HOOK_STATE["depth"] == 0:
                orig_init = popen_cls.__init__
                orig_wait = getattr(popen_cls, "wait", None)
                orig_communicate = getattr(popen_cls, "communicate", None)
                orig_poll = getattr(popen_cls, "poll", None)
                orig_exit = getattr(popen_cls, "__exit__", None)

                def _untrack_if_done(proc, force: bool = False):
                    pid = getattr(proc, "_ggu_tracked_ffmpeg_pid", None)
                    if pid and (force or getattr(proc, "returncode", None) is not None):
                        unregister_ffmpeg_pid(pid)
                        proc._ggu_tracked_ffmpeg_pid = None

                def _wrapped_init(self_proc, args, *remaining, **kwargs):
                    orig_init(self_proc, args, *remaining, **kwargs)
                    if _is_ffmpeg_or_ffprobe_args(args):
                        pid = getattr(self_proc, "pid", None)
                        if isinstance(pid, int) and pid > 0:
                            self_proc._ggu_tracked_ffmpeg_pid = pid
                            register_ffmpeg_pid(pid)

                def _wrapped_wait(self_proc, *a, **kw):
                    try:
                        return orig_wait(self_proc, *a, **kw)
                    finally:
                        _untrack_if_done(self_proc)

                def _wrapped_communicate(self_proc, *a, **kw):
                    try:
                        return orig_communicate(self_proc, *a, **kw)
                    finally:
                        _untrack_if_done(self_proc)

                def _wrapped_poll(self_proc, *a, **kw):
                    res = orig_poll(self_proc, *a, **kw)
                    if res is not None:
                        _untrack_if_done(self_proc, force=True)
                    return res

                def _wrapped_exit(self_proc, *a, **kw):
                    try:
                        return orig_exit(self_proc, *a, **kw)
                    finally:
                        _untrack_if_done(self_proc, force=True)

                _YTDLP_POPEN_HOOK_STATE.update({
                    "cls": popen_cls,
                    "orig_init": orig_init,
                    "orig_wait": orig_wait,
                    "orig_communicate": orig_communicate,
                    "orig_poll": orig_poll,
                    "orig_exit": orig_exit,
                })
                popen_cls.__init__ = _wrapped_init
                if callable(orig_wait):
                    popen_cls.wait = _wrapped_wait
                if callable(orig_communicate):
                    popen_cls.communicate = _wrapped_communicate
                if callable(orig_poll):
                    popen_cls.poll = _wrapped_poll
                if callable(orig_exit):
                    popen_cls.__exit__ = _wrapped_exit

            if _YTDLP_POPEN_HOOK_STATE["cls"] is popen_cls:
                _YTDLP_POPEN_HOOK_STATE["depth"] = int(_YTDLP_POPEN_HOOK_STATE["depth"]) + 1
                hooked = True

    errored = False
    try:
        yield
    except BaseException:
        errored = True
        raise
    finally:
        _ACTIVE_JOB_ID_TLS.job_id = prev_job_id
        if hooked:
            with _YTDLP_POPEN_HOOK_LOCK:
                depth = max(0, int(_YTDLP_POPEN_HOOK_STATE["depth"]) - 1)
                _YTDLP_POPEN_HOOK_STATE["depth"] = depth
                if depth == 0 and _YTDLP_POPEN_HOOK_STATE["cls"] is popen_cls:
                    popen_cls.__init__ = _YTDLP_POPEN_HOOK_STATE["orig_init"]
                    if _YTDLP_POPEN_HOOK_STATE["orig_wait"] is not None:
                        popen_cls.wait = _YTDLP_POPEN_HOOK_STATE["orig_wait"]
                    if _YTDLP_POPEN_HOOK_STATE["orig_communicate"] is not None:
                        popen_cls.communicate = _YTDLP_POPEN_HOOK_STATE["orig_communicate"]
                    if _YTDLP_POPEN_HOOK_STATE["orig_poll"] is not None:
                        popen_cls.poll = _YTDLP_POPEN_HOOK_STATE["orig_poll"]
                    if _YTDLP_POPEN_HOOK_STATE["orig_exit"] is not None:
                        popen_cls.__exit__ = _YTDLP_POPEN_HOOK_STATE["orig_exit"]
                    _YTDLP_POPEN_HOOK_STATE["cls"] = None
        if errored or (callable(cancel_check) and cancel_check()):
            kill_own_ffmpeg_children(job_id=job_id, only_tracked=True)
        else:
            _clear_job_ffmpeg_pids(job_id)


def _win32_child_ffmpeg_pids(root_pid: int) -> list[int]:
    """Enumerate ffmpeg.exe / ffprobe.exe descendants of ``root_pid`` via Toolhelp32."""
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    MAX_PATH = 260
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * MAX_PATH),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []

    children_by_parent: dict[int, list[tuple[int, str]]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                children_by_parent.setdefault(int(entry.th32ParentProcessID), []).append(
                    (int(entry.th32ProcessID), str(entry.szExeFile).lower())
                )
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    targets: list[int] = []
    queue = [root_pid]
    visited = {root_pid}
    while queue:
        parent = queue.pop(0)
        for pid, exe_name in children_by_parent.get(parent, ()):
            if pid in visited:
                continue
            visited.add(pid)
            queue.append(pid)
            if exe_name in ("ffmpeg.exe", "ffprobe.exe"):
                targets.append(pid)
    return targets


def _posix_child_ffmpeg_pids(root_pid: int) -> list[int]:
    """Enumerate ffmpeg / ffprobe descendants of ``root_pid`` via /proc without subprocesses."""
    if not os.path.isdir("/proc"):
        return []
    children_by_parent: dict[int, list[tuple[int, str]]] = {}
    try:
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                    stat_text = f.read()
                rparen = stat_text.rfind(")")
                if rparen < 0:
                    continue
                fields = stat_text[rparen + 2:].split()
                if len(fields) < 2:
                    continue
                ppid = int(fields[1])
                with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
                    comm = f.read().strip().lower()
                children_by_parent.setdefault(ppid, []).append((pid, comm))
            except OSError:
                continue
    except OSError:
        return []

    targets: list[int] = []
    queue = [root_pid]
    visited = {root_pid}
    while queue:
        parent = queue.pop(0)
        for pid, comm in children_by_parent.get(parent, ()):
            if pid in visited:
                continue
            visited.add(pid)
            queue.append(pid)
            if comm in ("ffmpeg", "ffprobe"):
                targets.append(pid)
    return targets


def _terminate_win32_pid(pid: int) -> bool:
    """Terminate a single Windows process handle immediately."""
    import ctypes
    from ctypes import wintypes

    PROCESS_TERMINATE = 0x0001
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def _terminate_pid(pid: int) -> bool:
    """Terminate a single PID cleanly across Windows and POSIX."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        res = _terminate_win32_pid(pid)
        return True if res is None else bool(res)
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False


def kill_own_ffmpeg_children(
    job_pid: int | None = None,
    only_tracked: bool = False,
    job_id: str | None = None,
) -> int:
    """Terminate tracked or owned ffmpeg/ffprobe child processes safely.

    When ``only_tracked=True`` or scoped to a ``job_pid`` / ``job_id``,
    unrelated processes such as DeepMediaInspectorDialog probes are untouched.
    """
    with _TRACKED_PIDS_LOCK:
        if job_id is not None:
            key = str(job_id)
            tracked = [pid for pid, jid in _TRACKED_FFMPEG_JOBS.items() if jid == key]
            for pid in tracked:
                _TRACKED_FFMPEG_PIDS.discard(pid)
                _TRACKED_FFMPEG_JOBS.pop(pid, None)
        elif job_pid is not None:
            if job_pid == os.getpid():
                tracked = list(_TRACKED_FFMPEG_PIDS)
                _TRACKED_FFMPEG_PIDS.clear()
                _TRACKED_FFMPEG_JOBS.clear()
            elif job_pid in _TRACKED_FFMPEG_PIDS:
                tracked = [job_pid]
                _TRACKED_FFMPEG_PIDS.discard(job_pid)
                _TRACKED_FFMPEG_JOBS.pop(job_pid, None)
            else:
                tracked = []
        else:
            tracked = list(_TRACKED_FFMPEG_PIDS)
            _TRACKED_FFMPEG_PIDS.clear()
            _TRACKED_FFMPEG_JOBS.clear()

    pids: set[int] = set(tracked)
    if job_id is None and not only_tracked:
        if job_pid is not None and job_pid != os.getpid():
            if isinstance(job_pid, int) and not isinstance(job_pid, bool) and job_pid > 0:
                pids.add(job_pid)
                try:
                    if sys.platform == "win32":
                        pids.update(_win32_child_ffmpeg_pids(job_pid))
                    else:
                        pids.update(_posix_child_ffmpeg_pids(job_pid))
                except Exception as exc:
                    logger.warning("Failed enumerating child ffmpeg PIDs for %s: %s", job_pid, exc)
        else:
            root_pid = job_pid if job_pid is not None else os.getpid()
            try:
                if sys.platform == "win32":
                    pids.update(_win32_child_ffmpeg_pids(root_pid))
                else:
                    pids.update(_posix_child_ffmpeg_pids(root_pid))
            except Exception as exc:
                logger.warning("Failed enumerating child ffmpeg PIDs: %s", exc)

    killed = 0
    own_pid = os.getpid()
    for pid in pids:
        if pid == own_pid:
            continue
        with _TRACKED_PIDS_LOCK:
            _TRACKED_FFMPEG_PIDS.discard(pid)
            _TRACKED_FFMPEG_JOBS.pop(pid, None)
        try:
            if _terminate_pid(pid):
                killed += 1
        except Exception as exc:
            logger.debug("Failed terminating ffmpeg PID %s: %s", pid, exc)
    return killed


def format_eta_clean(eta_seconds) -> str:
    """Format ETA seconds into clean rounded figures (e.g. '5m 49s' or '45s')."""
    try:
        if not eta_seconds or float(eta_seconds) <= 0:
            return "—"
    except (ValueError, TypeError):
        return "—"
    try:
        secs = int(round(float(eta_seconds)))
        if secs < 60:
            return f"{secs}s"
        mins = secs // 60
        rem_secs = secs % 60
        if mins < 60:
            return f"{mins}m {rem_secs:02d}s"
        hours = mins // 60
        rem_mins = mins % 60
        return f"{hours}h {rem_mins:02d}m"
    except Exception:
        return f"{eta_seconds}s"


def load_yt_dlp():
    """Import yt-dlp lazily so cold start does not pay for it before a download.
    Honors a module-level injection (used by tests to supply fakes)."""
    global yt_dlp
    if yt_dlp is not None:
        return yt_dlp
    try:
        import yt_dlp as _yt_dlp
    except ImportError:
        return None
    yt_dlp = _yt_dlp
    return yt_dlp


yt_dlp = None

PLAYLIST_EXPANSION_CAP = 500


def _collect_js_runtimes() -> dict:
    """Return available JS runtime definitions for yt-dlp challenge solving."""
    js_runtimes = {}
    try:
        import shutil
        qjs_bin = get_default_qjs_path()
        if qjs_bin and os.path.exists(qjs_bin):
            js_runtimes["quickjs"] = {"path": qjs_bin}
        for rt in ("node", "deno", "bun", "qjs"):
            key = "quickjs" if rt == "qjs" else rt
            if key in js_runtimes:
                continue
            rt_path = shutil.which(rt)
            if rt_path:
                js_runtimes[key] = {"path": rt_path}
    except Exception as exc:
        logger.warning("Failed collecting JS runtimes: %s", exc)
    return js_runtimes


def _apply_impersonate_opts(ydl_opts: dict) -> None:
    """Configure browser TLS impersonation when curl_cffi support is present."""
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        target = ImpersonateTarget.from_str("chrome")
        ydl_opts["impersonate"] = target
        ydl_opts.setdefault("extractor_args", {})["generic"] = ["impersonate"]
    except Exception as exc:
        logger.debug("Browser TLS impersonation unavailable: %s", exc)


def _apply_cookies_and_proxy(ydl_opts: dict, settings: dict, *, policy=None) -> None:
    """Apply cookies and proxy configuration from settings onto ydl_opts."""
    if not settings:
        return
    browser = settings.get("cookies_browser")
    cookies_file = settings.get("cookies_file")
    if cookies_file and os.path.exists(cookies_file):
        ydl_opts["cookiefile"] = _stage_cookiefile_for_policy(cookies_file, policy=policy)
    elif browser and browser not in ("None", "custom", "Custom cookies.txt file..."):
        ydl_opts["cookiesfrombrowser"] = (browser.lower(),)

    proxy = settings.get("proxy")
    if proxy:
        ydl_opts["proxy"] = proxy


def apply_sponsorblock_and_chapter_opts(ydl_opts: dict, settings: dict) -> dict:
    """Apply SponsorBlock, chapter embedding, and chapter splitting options onto *ydl_opts*."""
    cfg = settings if isinstance(settings, dict) else {}
    postprocessors = ydl_opts.get("postprocessors")
    if not isinstance(postprocessors, list):
        postprocessors = []
        ydl_opts["postprocessors"] = postprocessors

    mode = normalize_sponsorblock_mode(cfg.get("sponsorblock_mode", "off"))
    if "sponsorblock_categories" in cfg:
        categories = normalize_sponsorblock_categories(cfg.get("sponsorblock_categories"))
    else:
        categories = list(DEFAULT_SPONSORBLOCK_CATEGORIES)

    if mode != "off" and categories:
        postprocessors.append({
            "key": "SponsorBlock",
            "categories": list(categories),
            "when": "after_filter",
        })
        if mode == "mark":
            modify_pp = {
                "key": "ModifyChapters",
                "sponsorblock_chapter_title": "[SponsorBlock]: %(category_names)l",
            }
        else:
            modify_pp = {
                "key": "ModifyChapters",
                "remove_sponsor_segments": set(categories),
            }
        meta_idx = next(
            (i for i, pp in enumerate(postprocessors) if isinstance(pp, dict) and pp.get("key") == "FFmpegMetadata"),
            None,
        )
        if meta_idx is not None:
            postprocessors.insert(meta_idx, modify_pp)
        else:
            postprocessors.append(modify_pp)

    embed_chapters = _coerce_bool(cfg.get("embed_chapters", True), True)
    if embed_chapters:
        existing_meta = next(
            (pp for pp in postprocessors if isinstance(pp, dict) and pp.get("key") == "FFmpegMetadata"),
            None,
        )
        if existing_meta is not None:
            existing_meta["add_chapters"] = True
        else:
            postprocessors.append({"key": "FFmpegMetadata", "add_chapters": True})

    split_chapters = _coerce_bool(cfg.get("split_chapters", False), False)
    if split_chapters:
        postprocessors.append({"key": "FFmpegSplitChapters", "force_keyframes": False})
        existing_outtmpl = ydl_opts.get("outtmpl")
        if isinstance(existing_outtmpl, dict):
            outtmpl_dict = dict(existing_outtmpl)
        elif isinstance(existing_outtmpl, str) and existing_outtmpl:
            outtmpl_dict = {"default": existing_outtmpl}
        else:
            outtmpl_dict = {}
        outtmpl_dict["chapter"] = CHAPTER_OUTPUT_TEMPLATE
        ydl_opts["outtmpl"] = outtmpl_dict

    return ydl_opts


def _is_credential_auth_mode(auth_mode) -> bool:
    """Return True only when the session's auth_mode represents username/password credentials."""
    mode = str(auth_mode or "credentials").strip().lower()
    if mode in _NON_CREDENTIAL_COOKIE_MODES or "cookie" in mode:
        return False
    return mode in _CREDENTIAL_AUTH_MODES


def _resolve_domain_session_for_url(url: str) -> tuple[str, dict | None]:
    """Resolve an active AuthManager session by walking exact host then parent domains."""
    try:
        from ..auth.manager import AuthManager, domain_lookup_candidates
        host = AuthManager.extract_domain(url)
        if not host:
            return "", None
        for candidate in domain_lookup_candidates(host):
            session = AuthManager.resolve_domain_session(candidate)
            if session:
                return (session.get("domain") or candidate), session
    except Exception as exc:
        logger.warning("Failed resolving domain session for %s: %s", url, exc)
    return "", None


def _inject_domain_auth(ydl_opts: dict, url: str, log=None) -> None:
    """Inject stored DPAPI credentials into ydl_opts when auth_mode allows credentials."""
    matched_domain, session = _resolve_domain_session_for_url(url)
    if not session:
        return
    auth_mode = session.get("auth_mode", "credentials")
    if not _is_credential_auth_mode(auth_mode):
        if log:
            log(f"[INFO] Active domain session for {matched_domain} uses '{auth_mode}'; skipping credential injection.")
        return
    account_lbl = session.get("account_label")
    sec = session.get("secret")
    if account_lbl and sec:
        ydl_opts["username"] = account_lbl
        ydl_opts["password"] = sec
        if log:
            log(f"[INFO] Injected stored DPAPI account credentials for domain: {matched_domain} ({account_lbl})")
    elif log:
        log(f"[INFO] Injected active domain session for: {matched_domain}")


def _resolve_entry_url(entry: dict, playlist_url: str) -> str:
    """Resolve a flat playlist entry's URL, preserving valid non-YouTube and relative URLs."""
    ie_key = str(entry.get("ie_key") or "").lower()
    raw_candidates = [
        entry.get("webpage_url"),
        entry.get("original_url"),
        entry.get("url"),
    ]
    if "youtube" in ie_key and entry.get("id"):
        raw_candidates.append(entry.get("id"))

    for raw in raw_candidates:
        if not isinstance(raw, str):
            continue
        candidate = raw.strip()
        if not candidate:
            continue
        if candidate.startswith("//"):
            candidate = f"https:{candidate}"
        lower = candidate.lower()
        if lower.startswith(("http://", "https://")):
            return candidate
        parsed = urllib.parse.urlparse(candidate)
        if parsed.scheme:
            # Preserve valid non-HTTP schemes if explicitly present (e.g. rtmp, ftp)
            return candidate
        if "youtube" in ie_key and "/" not in candidate:
            return f"https://www.youtube.com/watch?v={candidate}"
        if candidate.startswith(("/", "./", "../")) or (
            ("/" in candidate or "." in candidate)
            and not any(ch.isspace() for ch in candidate)
        ):
            joined = urllib.parse.urljoin(playlist_url, candidate)
            if joined.lower().startswith(("http://", "https://")):
                return joined
    return ""


def _make_shorts_match_filter(shorts_mode: str):
    """Build a yt-dlp ``match_filter`` callable for ``exclude_shorts`` / ``only_shorts``."""
    mode = normalize_shorts_filter(shorts_mode)
    if mode == "all":
        return None

    def _match_filter(info_dict, *, incomplete: bool = False):
        if not isinstance(info_dict, dict):
            return None
        short = is_short_entry(info_dict)
        if mode == "exclude_shorts":
            if short:
                return "Skipped Short (shorts_filter=exclude_shorts)"
            return None
        if mode == "only_shorts":
            if short:
                return None
            if incomplete:
                raw_dur = info_dict.get("duration")
                if raw_dur is not None and not isinstance(raw_dur, bool):
                    try:
                        if float(raw_dur) > 60:
                            return "Skipped non-Short (shorts_filter=only_shorts)"
                    except (TypeError, ValueError):
                        pass
                return None
            return "Skipped non-Short (shorts_filter=only_shorts)"
        return None

    return _match_filter


def expand_playlist_urls(urls, log=None, max_items=PLAYLIST_EXPANSION_CAP, settings=None):
    """Expand playlist URLs into individual (title, url) pairs via cheap flat extraction.

    Non-playlist URLs pass through with an empty title. Anything that fails to
    expand is kept as-is so the normal download path can report a proper error.
    """
    yt_dlp_mod = load_yt_dlp()
    if yt_dlp_mod is None or not urls:
        return [("", u) for u in urls]
    expanded = []
    max_items = max(1, int(max_items or PLAYLIST_EXPANSION_CAP))
    settings = dict(settings or {})
    shorts_filter = normalize_shorts_filter(settings.get("shorts_filter", "all"))

    base_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "remote_components": ["ejs:github"],
    }
    apply_cache_policy_ytdlp_opts(base_opts)
    js_runtimes = _collect_js_runtimes()
    if js_runtimes:
        base_opts["js_runtimes"] = js_runtimes
    _apply_impersonate_opts(base_opts)
    _apply_cookies_and_proxy(base_opts, settings)

    try:
        for url in urls:
            per_url_opts = dict(base_opts)
            if "extractor_args" in base_opts:
                per_url_opts["extractor_args"] = {k: list(v) if isinstance(v, list) else v for k, v in base_opts["extractor_args"].items()}
            _inject_domain_auth(per_url_opts, url, log=log)

            info = None
            try:
                with yt_dlp_mod.YoutubeDL(per_url_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
            except Exception as error:
                if log:
                    log(f"[INFO] Playlist pre-check skipped for {url}: {error}")

            raw_entries = info.get("entries") if isinstance(info, dict) else None
            if isinstance(info, dict) and info.get("_type") == "playlist" and raw_entries is not None:
                entries = []
                capped = False
                filtered_count = 0
                for entry in raw_entries:
                    if not isinstance(entry, dict):
                        continue
                    entry_url = _resolve_entry_url(entry, url)
                    if not entry_url:
                        continue
                    if shorts_filter != "all":
                        check_entry = (
                            entry
                            if entry.get("webpage_url")
                            else {**entry, "webpage_url": entry_url}
                        )
                        short = is_short_entry(check_entry)
                        if shorts_filter == "exclude_shorts" and short:
                            filtered_count += 1
                            continue
                        if shorts_filter == "only_shorts" and not short:
                            filtered_count += 1
                            continue
                    if len(entries) >= max_items:
                        capped = True
                        break
                    entries.append((entry.get("title") or entry_url, entry_url))
                if entries:
                    if log:
                        msg = f"[INFO] Playlist detected: expanding into {len(entries)} item(s)"
                        if filtered_count:
                            msg += f" ({filtered_count} filtered by shorts_filter={shorts_filter})"
                        if capped:
                            msg += " (capped)"
                        log(msg)
                    expanded.extend(entries)
                elif filtered_count:
                    if log:
                        log(
                            f"[INFO] Playlist detected: 0 matching item(s) after shorts_filter={shorts_filter} "
                            f"({filtered_count} excluded)"
                        )
                else:
                    expanded.append(("", url))
            else:
                expanded.append(("", url))
    except Exception as exc:
        logger.warning("Playlist expansion failed; falling back to raw URLs: %s", exc)
        if log:
            log(f"[WARNING] Playlist expansion failed; using raw URLs: {exc}")
        return [("", u) for u in urls]

    # Deduplicate identical media URLs while keeping the first title.
    result = []
    seen = set()
    for title, url in expanded:
        if url in seen:
            continue
        seen.add(url)
        result.append((title, url))
    return result


class YTDLPEventLogger:
    """Forward yt-dlp messages into a sink callable, preserving phase diagnostics."""

    _PHASE_DIAGNOSTIC_PREFIXES = (
        "[merger]",
        "[ffmpeg]",
        "[customreencode]",
        "[customaudioconvert]",
        "[extractaudio]",
        "[metadata]",
        "[embedthumbnail]",
    )
    _FRAGMENT_PROGRESS_RE = re.compile(
        r"\b(?:downloading|skipping)\s+fragment\s+\d+|\bfrag(?:ment)?\s+\d+\s*(?:/|of)\s*\d+",
        re.IGNORECASE,
    )

    def __init__(self, emit):
        self._emit = emit
        self._last_log_time = 0

    def debug(self, message):
        if not message:
            return
        text = str(message).strip()
        lower = text.lower()
        if lower.startswith("[download]") or lower.startswith("[debug]") or self._FRAGMENT_PROGRESS_RE.search(text):
            return
        clean_msg = re.sub(r"^\[[^\]]+\]\s*", "", text)
        if lower.startswith(self._PHASE_DIAGNOSTIC_PREFIXES):
            self._emit(f"[STATUS] {clean_msg or text}")
            return
        now = time.time()
        if now - self._last_log_time >= 10.0:
            self._last_log_time = now
            self._emit(f"[STATUS] {clean_msg}")

    def warning(self, message):
        text = str(message or "").strip()
        if (
            "No supported JavaScript runtime could be found" in text
            or "JavaScript runtime has been deprecated" in text
            or "--paths is ignored since an absolute path is given in output template" in text
        ):
            return
        clean_msg = re.sub(r"^\[[^\]]+\]\s*", "", text)
        self._emit(f"[WARNING] {clean_msg}")

    def error(self, message):
        clean_msg = re.sub(r"^\[[^\]]+\]\s*", "", str(message or "").strip())
        self._emit(f"[ERROR] {clean_msg}")


def _call_with_arity(fn, args_4):
    """Invoke a callback with 4, 3, or 2 positional arguments based on its signature."""
    if fn is None:
        return
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_count = sum(
            1 for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
    except (ValueError, TypeError):
        has_varargs = True
        pos_count = len(args_4)

    if has_varargs or pos_count >= 4:
        fn(*args_4)
    elif pos_count == 3:
        fn(*args_4[:3])
    else:
        fn(*args_4[:2])


def _is_rate_limit_error(error) -> bool:
    """Return True if an error looks like HTTP 429 or platform rate limiting."""
    text = str(error).lower()
    return any(hint in text for hint in _RATE_LIMIT_HINTS)


def _is_retryable_network_or_rate_error(error) -> bool:
    """Return True for transient network errors or HTTP 429 rate-limit errors."""
    checker = getattr(network_service, "looks_like_retryable_error", None)
    if callable(checker) and checker(error):
        return True
    return looks_like_connection_error(error) or _is_rate_limit_error(error)


class DownloadEngine:
    """Runs a download queue concurrently and reports structured events through callables."""

    def __init__(
        self,
        settings,
        log=None,
        status=None,
        progress=None,
        error=None,
        cancel=None,
        on_item_started=None,
        on_item_finished=None,
        archive_db: ArchiveDB | None = None,
        archive_db_path: Path | str | None = None,
        on_queue_snapshot=None,
        on_aggregate_progress=None,
        pacer: DomainPacer | None = None,
    ):
        self.settings = dict(settings or {})
        self._log = log or (lambda message: None)
        self._status = status or (lambda text: None)
        self._progress = progress or (lambda data: None)
        self._error = error or (lambda url, message: None)
        self._cancel = cancel or (lambda: False)
        self._cancel_event = threading.Event()
        self._on_item_started_cb = on_item_started
        self._on_item_finished_cb = on_item_finished
        self._archive_db: ArchiveDB | None = archive_db
        self._archive_db_path: Path | str | None = archive_db_path
        self._active_archive_db: ArchiveDB | None = None
        self._active_archive_db_refs: int = 0
        self._db_open_lock = threading.Lock()
        self._on_queue_snapshot_cb = on_queue_snapshot
        self._on_aggregate_progress_cb = on_aggregate_progress
        self._pacer: DomainPacer = pacer if pacer is not None else get_domain_pacer()

        self._tls = threading.local()
        self._state_lock = threading.RLock()
        self._current_job: DownloadJob | None = None
        self._last_result: dict = {}

        self._stats_lock = threading.RLock()
        self.active_stats: dict[str, dict] = {}
        self._last_aggregate_emit: float = 0.0

        self._queue_lock = threading.RLock()
        self._queue_cond = threading.Condition(self._queue_lock)
        self._snapshot_lock = threading.Lock()
        self._domain_semaphores_lock = threading.Lock()
        self._domain_semaphores: dict[str, threading.Semaphore] = {}
        self._per_domain_limit: int = _PER_DOMAIN_CONCURRENCY_CAP

        self._queue_jobs: list[DownloadJob] = []
        self.jobs: dict[str, DownloadJob] = {}
        self._jobs_by_id: dict[str, DownloadJob] = {}
        self._pause_events: dict[str, threading.Event] = {}
        self._paused_temp_dirs: dict[str, str] = {}
        self._resumed_job_ids: set[str] = set()
        self._resumed_jobs_by_url: dict[str, DownloadJob] = {}
        self._in_flight_job_ids: set[str] = set()
        self._in_flight_worker_count: int = 0

    @property
    def pacer(self) -> DomainPacer:
        """Return the universal domain-scoped pacer used by this engine."""
        return self._pacer

    def _resolve_batch_pacing_mode(self, settings: dict | None = None) -> str:
        cfg = self.settings if settings is None else settings
        if not isinstance(cfg, dict):
            return normalize_batch_pacing("auto")
        return normalize_batch_pacing(cfg.get("batch_pacing", "auto"))

    def _resolve_domain_batch_count(
        self,
        url: str,
        settings: dict | None = None,
        *,
        extra_count: int = 0,
    ) -> int | None:
        counts: list[int] = []
        if url:
            tracked = self._pacer.get_domain_batch_count(url)
            if tracked > 0:
                counts.append(tracked)
        cfg = self.settings if settings is None else settings
        if isinstance(cfg, dict):
            for key in ("batch_count", "playlist_count"):
                raw = cfg.get(key)
                if raw is not None and not isinstance(raw, bool):
                    try:
                        val = int(raw)
                        if val > 0:
                            counts.append(val)
                    except (TypeError, ValueError):
                        pass
        if extra_count > 0:
            counts.append(int(extra_count))
        return max(counts) if counts else None

    def _emit_pacing_log(self, message: str) -> None:
        if not message:
            return
        self._status(message)
        self._log(f"[INFO] {message}")

    def _apply_domain_pacing_ytdlp_opts(
        self,
        ydl_opts: dict,
        url: str,
        settings: dict | None = None,
        *,
        extra_count: int = 0,
    ) -> dict:
        mode = self._resolve_batch_pacing_mode(settings)
        batch_count = self._resolve_domain_batch_count(url, settings, extra_count=extra_count)
        if not url and mode == "auto" and batch_count is None:
            return ydl_opts
        return self._pacer.apply_ytdlp_sleep_opts(
            ydl_opts,
            url or "unknown",
            batch_count=batch_count,
            mode=mode,
        )

    def _wait_for_domain_pacing(
        self,
        job: DownloadJob,
        *,
        pause_event: threading.Event | None = None,
        active_db: ArchiveDB | None = None,
    ) -> str | None:
        """Apply shared domain cooldown + batch-aware jitter gap before a job starts."""
        mode = self._resolve_batch_pacing_mode(self.settings)
        batch_count = self._resolve_domain_batch_count(job.url, self.settings)
        self._pacer.wait_before_start(
            job.url,
            batch_count=batch_count,
            mode=mode,
            cancel_event=self._cancel_event,
            is_cancelled=lambda: self.cancelled() or (pause_event is not None and pause_event.is_set()),
            on_log=self._emit_pacing_log,
            honor_cooldown=True,
        )
        if self.cancelled():
            job.mark_cancelled()
            self.last_result = {}
            return "cancelled"
        if pause_event is not None and pause_event.is_set():
            self._pause_job_and_persist(job, db=active_db)
            self.last_result = {}
            return "paused"
        return None

    @property
    def current_job(self) -> DownloadJob | None:
        if getattr(self._tls, "in_worker", False):
            return getattr(self._tls, "current_job", None)
        with self._state_lock:
            return self._current_job

    @current_job.setter
    def current_job(self, value: DownloadJob | None) -> None:
        if getattr(self._tls, "in_worker", False):
            self._tls.current_job = value
        with self._state_lock:
            self._current_job = value

    @property
    def last_result(self) -> dict:
        if getattr(self._tls, "in_worker", False):
            return getattr(self._tls, "last_result", {})
        with self._state_lock:
            return self._last_result

    @last_result.setter
    def last_result(self, value: dict) -> None:
        if getattr(self._tls, "in_worker", False):
            self._tls.last_result = value
        with self._state_lock:
            self._last_result = value

    @staticmethod
    def _resolve_max_workers(settings: dict) -> int:
        if "max_concurrent_downloads" not in settings:
            return 1
        raw = settings.get("max_concurrent_downloads")
        if isinstance(raw, bool):
            return 3
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            return 3
        return max(1, min(8, parsed))

    def _current_active_worker_count(self) -> int:
        with self._queue_lock:
            if self._in_flight_worker_count > 0:
                return self._in_flight_worker_count
        with self._stats_lock:
            return max(1, len(self.active_stats))

    def _get_domain_semaphore(self, url: str) -> threading.Semaphore:
        domain = _extract_domain_key(url)
        with self._domain_semaphores_lock:
            sem = self._domain_semaphores.get(domain)
            if sem is None:
                sem = threading.Semaphore(self._per_domain_limit)
                self._domain_semaphores[domain] = sem
            return sem

    def _get_pause_event(self, job_id: str) -> threading.Event:
        key = str(job_id or "")
        with self._queue_lock:
            ev = self._pause_events.get(key)
            if ev is None:
                ev = threading.Event()
                self._pause_events[key] = ev
            return ev

    def _find_job(self, job_id_or_url: str) -> DownloadJob | None:
        key = str(job_id_or_url or "")
        with self._queue_lock:
            job = self._jobs_by_id.get(key)
            if job is not None:
                return job
            for candidate in self._queue_jobs:
                if candidate.job_id == key:
                    return candidate
            job = self.jobs.get(key)
            if job is not None:
                return job
            return self._resumed_jobs_by_url.get(key)

    @property
    def archive_db(self) -> ArchiveDB | None:
        """Return the caller-supplied or active ArchiveDB instance, if any."""
        return self._archive_db or self._active_archive_db

    def _resolve_archive_db_path(self) -> Path | None:
        raw = self._archive_db_path or self.settings.get("archive_db_path")
        return Path(raw) if raw else None

    @contextlib.contextmanager
    def _open_archive_db(self):
        """Yield an ArchiveDB instance, closing it on exit only if opened internally."""
        if get_cache_policy().is_private():
            yield None
            return
        if self._archive_db is not None:
            yield self._archive_db
            return
        with self._db_open_lock:
            if self._active_archive_db is None:
                self._active_archive_db = ArchiveDB(self._resolve_archive_db_path())
            self._active_archive_db_refs += 1
            db = self._active_archive_db
        try:
            yield db
        finally:
            to_close = None
            with self._db_open_lock:
                self._active_archive_db_refs = max(0, self._active_archive_db_refs - 1)
                if self._active_archive_db_refs == 0 and self._active_archive_db is not None:
                    to_close = self._active_archive_db
                    self._active_archive_db = None
            if to_close is not None:
                to_close.close()

    @staticmethod
    def _extract_media_metadata(info, is_audio: bool = False) -> tuple[str, str, str, int, int]:
        """Extract (extractor, video_id, format_id, height, abr) from yt-dlp info dict."""
        if not isinstance(info, dict):
            return "", "", "", 0, 0
        extractor = str(
            info.get("extractor")
            or info.get("extractor_key")
            or info.get("ie_key")
            or ""
        ).strip()
        video_id = str(info.get("id") or "").strip()

        candidates = [info]
        for list_key in ("requested_formats", "requested_downloads"):
            items = info.get(list_key)
            if isinstance(items, (list, tuple)):
                candidates.extend(item for item in items if isinstance(item, dict))

        heights: list[int] = []
        abrs: list[int] = []
        for item in candidates:
            raw_h = item.get("height")
            if raw_h is not None and not isinstance(raw_h, bool):
                try:
                    h_val = int(round(float(raw_h)))
                    if h_val > 0:
                        heights.append(h_val)
                except (TypeError, ValueError):
                    pass
            raw_abr = item.get("abr")
            if raw_abr is None and is_audio and item.get("vcodec") in (None, "none"):
                raw_abr = item.get("tbr")
            if raw_abr is not None and not isinstance(raw_abr, bool):
                try:
                    abr_val = int(round(float(raw_abr)))
                    if abr_val > 0:
                        abrs.append(abr_val)
                except (TypeError, ValueError):
                    pass

        format_id = str(info.get("format_id") or "").strip()
        if not format_id:
            fmt_ids = [
                str(item.get("format_id")).strip()
                for item in (info.get("requested_formats") or [])
                if isinstance(item, dict) and item.get("format_id")
            ]
            format_id = "+".join(fmt_ids)

        return (
            extractor,
            video_id,
            format_id,
            max(heights, default=0),
            max(abrs, default=0),
        )

    def cancel(self) -> None:
        """Request cooperative cancellation of active and queued downloads."""
        self._cancel_event.set()
        with self._queue_lock:
            self._queue_cond.notify_all()

    def cancelled(self) -> bool:
        return bool(self._cancel_event.is_set() or self._cancel())

    def _sleep(self, seconds: float) -> bool:
        """Sleep in short increments so cancellation or pause interrupts backoff promptly.

        Returns False if cancelled or paused during sleep, True otherwise.
        """
        job = self.current_job
        pause_event = self._get_pause_event(job.job_id) if job is not None else None
        remaining = max(0.0, float(seconds))
        while remaining > 0:
            if self.cancelled() or (pause_event is not None and pause_event.is_set()):
                return False
            step = min(0.1, remaining)
            time.sleep(step)
            remaining -= step
        return not self.cancelled() and not (pause_event is not None and pause_event.is_set())

    @staticmethod
    def _backoff_seconds(retry_index: int) -> float:
        """Compute exponential backoff delay in seconds for the given 1-based retry."""
        base = max(0.1, float(RETRY_WAIT_SECONDS))
        return min(base * (2 ** max(0, retry_index - 1)), 60.0)

    @staticmethod
    def _disk_guard_message(free_bytes, required_bytes):
        if free_bytes >= required_bytes:
            return ""
        return (
            "insufficient disk space: need "
            f"{format_bytes(required_bytes)}, only {format_bytes(free_bytes)} free on the target drive"
        )

    def _resolve_ffprobe_path(self, ffmpeg_path: str = "") -> str | None:
        """Call probe.get_ffprobe_binary_path with custom_ffmpeg_path when supported."""
        from ..services.probe import get_ffprobe_binary_path

        custom = ffmpeg_path or self.settings.get("ffmpeg_path", "") or ""
        try:
            sig = inspect.signature(get_ffprobe_binary_path)
            if "custom_ffmpeg_path" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return get_ffprobe_binary_path(custom_ffmpeg_path=custom)
        except (ValueError, TypeError) as exc:
            logger.debug("Could not inspect get_ffprobe_binary_path signature: %s", exc)
        return get_ffprobe_binary_path()

    @staticmethod
    def _call_probe_media_file(target: str, ffprobe_path: str | None = None, timeout: int = 20) -> dict:
        """Call probe.probe_media_file while staying compatible with custom or mocked signatures."""
        from ..services.probe import probe_media_file

        kwargs: dict = {}
        try:
            sig = inspect.signature(probe_media_file)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if ffprobe_path and ("ffprobe_path" in params or has_var_kw):
                kwargs["ffprobe_path"] = ffprobe_path
            if "timeout" in params or has_var_kw:
                kwargs["timeout"] = timeout
        except (ValueError, TypeError):
            if ffprobe_path:
                kwargs["ffprobe_path"] = ffprobe_path
            kwargs["timeout"] = timeout
        return probe_media_file(target, **kwargs)

    @staticmethod
    def _file_probe_signature(path: str) -> tuple[str, int, int, int] | None:
        """Return a canonical (path, size, mtime_ns, inode) key for probe cache validation."""
        if not path:
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (
            os.path.normcase(os.path.abspath(path)),
            int(st.st_size),
            int(st.st_mtime_ns),
            int(st.st_ino),
        )

    def _take_verified_probe(self, final_file: str) -> dict | None:
        """Consume thread-local verified probe metadata if it matches the current file stat."""
        cached = getattr(self._tls, "_verified_probe", None)
        self._tls._verified_probe = None
        if not isinstance(cached, tuple) or len(cached) != 2:
            return None
        cached_sig, cached_probe = cached
        if not isinstance(cached_probe, dict) or not cached_probe.get("success"):
            return None
        current_sig = self._file_probe_signature(final_file)
        if current_sig is None or cached_sig != current_sig:
            return None
        return cached_probe

    def _verify_integrity(self, final_file, ffmpeg_path: str = ""):
        """Fail broken or placeholder outputs instead of reporting false success."""
        self._tls._verified_probe = None
        if self.cancelled():
            raise DownloadCancelled("Download cancelled by user")
        if not final_file or not os.path.isfile(final_file):
            raise ValueError("media integrity check failed: output file was not created")
        try:
            pre_stat = os.stat(final_file)
        except OSError as exc:
            raise ValueError("media integrity check failed: output file was not created") from exc
        size = pre_stat.st_size
        if size < 32 * 1024:
            raise ValueError(
                f"media integrity check failed: output is only {format_bytes(size)} - likely a broken placeholder"
            )
        pre_sig = (
            os.path.normcase(os.path.abspath(final_file)),
            int(pre_stat.st_size),
            int(pre_stat.st_mtime_ns),
            int(pre_stat.st_ino),
        )
        ffprobe_exe = self._resolve_ffprobe_path(ffmpeg_path)
        if ffprobe_exe:
            res = self._call_probe_media_file(final_file, ffprobe_path=ffprobe_exe, timeout=20)
            if self.cancelled():
                raise DownloadCancelled("Download cancelled by user")
            if not isinstance(res, dict) or not res.get("success"):
                err_detail = res.get("error") if isinstance(res, dict) else "ffprobe failed"
                raise ValueError(f"media integrity check failed: {err_detail or 'ffprobe failed'}")
            if not res.get("is_healthy", True):
                raise ValueError("media integrity check failed: ffprobe reports unhealthy streams")
            post_sig = self._file_probe_signature(final_file)
            if post_sig is not None and post_sig == pre_sig:
                self._tls._verified_probe = (post_sig, res)
            return res
        return None

    @staticmethod
    def _resolve_final_file(info, output_dir, started_at, target_ext):
        """Find the actual post-processed output produced by yt-dlp.

        yt-dlp does not reliably return ``filepath`` after remuxing or
        recoding. Prefer an explicit final path, then walk ``output_dir``
        recursively so subdirectory filename patterns also resolve cleanly.
        """
        target_ext = str(target_ext or "").lower().lstrip(".")
        candidates = []

        def add_candidate(value):
            if isinstance(value, str) and value and value not in candidates:
                candidates.append(value)

        if isinstance(info, dict):
            info_items = [info]
            if isinstance(info.get("entries"), (list, tuple)):
                info_items.extend(item for item in info["entries"] if isinstance(item, dict))
            for item_info in info_items:
                for key in ("filepath", "_filename"):
                    add_candidate(item_info.get(key))
                for item in item_info.get("requested_downloads") or []:
                    if isinstance(item, dict):
                        add_candidate(item.get("filepath"))
                        add_candidate(item.get("_filename"))
                for source, destination in (item_info.get("__files_to_move") or {}).items():
                    add_candidate(destination)
                    add_candidate(source)

        def matches_target(path):
            return not target_ext or os.path.splitext(path)[1].lower() == f".{target_ext}"

        for path in candidates:
            if os.path.isfile(path) and matches_target(path):
                return path

        try:
            recent_outputs = []
            for root, dirs, files in os.walk(output_dir):
                dirs[:] = [d for d in dirs if not d.startswith(".ggu_work_")]
                for name in files:
                    path = os.path.join(root, name)
                    lower_name = name.lower()
                    if (
                        not os.path.isfile(path)
                        or not matches_target(path)
                        or lower_name.endswith((".part", ".ytdl"))
                        or ".temp." in lower_name
                        or ".ggu-conv." in lower_name
                        or ".ggu-converted." in lower_name
                        or re.search(r"\.f\d+\.", lower_name)
                    ):
                        continue
                    if os.path.getmtime(path) >= started_at - 2:
                        recent_outputs.append(path)
            if recent_outputs:
                return max(recent_outputs, key=os.path.getmtime)
        except OSError as exc:
            logger.warning("Failed scanning output directory %s for final file: %s", output_dir, exc)
        return ""

    def _update_active_stat(
        self,
        job_key: str,
        *,
        speed_bps: float = 0.0,
        downloaded_bytes: float = 0.0,
        total_bytes: float = 0.0,
        pct: float = 0.0,
    ) -> None:
        if not job_key:
            return
        with self._stats_lock:
            self.active_stats[job_key] = {
                "speed_bps": max(0.0, float(speed_bps or 0.0)),
                "downloaded_bytes": max(0.0, float(downloaded_bytes or 0.0)),
                "total_bytes": max(0.0, float(total_bytes or 0.0)),
                "pct": max(0.0, min(100.0, float(pct or 0.0))),
            }

    def _remove_active_stat(self, job_key: str) -> None:
        if not job_key:
            return
        with self._stats_lock:
            self.active_stats.pop(job_key, None)

    def compute_aggregate_telemetry(self) -> dict:
        """Compute combined speed, transferred bytes, and weighted overall % from active_stats."""
        with self._stats_lock:
            stats_copy = {k: dict(v) for k, v in self.active_stats.items()}
        with self._queue_lock:
            total_jobs = len(self._queue_jobs)

        active_count = len(stats_copy)
        total_count = total_jobs if total_jobs > 0 else max(1, active_count)
        combined_speed = sum(max(0.0, float(entry.get("speed_bps") or 0.0)) for entry in stats_copy.values())
        total_downloaded = sum(max(0.0, float(entry.get("downloaded_bytes") or 0.0)) for entry in stats_copy.values())
        total_bytes = sum(max(0.0, float(entry.get("total_bytes") or 0.0)) for entry in stats_copy.values())

        known_dl = sum(
            max(0.0, float(entry.get("downloaded_bytes") or 0.0))
            for entry in stats_copy.values()
            if float(entry.get("total_bytes") or 0.0) > 0
        )
        known_tot = sum(
            float(entry.get("total_bytes") or 0.0)
            for entry in stats_copy.values()
            if float(entry.get("total_bytes") or 0.0) > 0
        )
        if known_tot > 0:
            weighted_pct = max(0.0, min(100.0, (known_dl / known_tot) * 100.0))
        elif active_count > 0:
            weighted_pct = max(
                0.0,
                min(100.0, sum(float(entry.get("pct") or 0.0) for entry in stats_copy.values()) / active_count),
            )
        else:
            weighted_pct = 0.0

        status_text = f"Downloading {active_count} / {total_count}" if active_count > 0 else "Idle"
        transferred_str = (
            f"{format_bytes(total_downloaded)} / {format_bytes(total_bytes)}"
            if total_bytes > 0
            else format_bytes(total_downloaded)
        )
        return {
            "status": status_text,
            "active": active_count,
            "total": total_count,
            "speed_bps": combined_speed,
            "download_rate": format_rate(combined_speed),
            "downloaded_bytes": int(total_downloaded),
            "total_bytes": int(total_bytes),
            "transferred": transferred_str,
            "pct": weighted_pct,
            "progress": weighted_pct,
            "jobs": stats_copy,
        }

    def _on_aggregate_progress(self, telemetry: dict) -> None:
        pass  # overridden by adapters that want aggregate multi-worker telemetry

    def _emit_aggregate_telemetry(self, *, force: bool = False) -> dict | None:
        """Emit ~100ms throttled aggregate telemetry and status update."""
        now = time.monotonic()
        with self._stats_lock:
            if not force and (now - self._last_aggregate_emit) < 0.1:
                return None
            self._last_aggregate_emit = now
        payload = self.compute_aggregate_telemetry()
        if payload["active"] > 0:
            self._status(payload["status"])
        self._on_aggregate_progress(dict(payload))
        if self._on_aggregate_progress_cb is not None:
            try:
                self._on_aggregate_progress_cb(dict(payload))
            except Exception as exc:
                logger.warning("Aggregate progress callback failed: %s", exc)
        return payload

    def pause_job(self, job_id: str) -> bool:
        """Pause a queued or active job without deleting its partial files."""
        snapshot_jobs: list[DownloadJob] | None = None
        with self._queue_lock:
            job = self._find_job(job_id)
            if job is None or job.is_terminal:
                return False
            pause_ev = self._get_pause_event(job.job_id)
            pause_ev.set()
            if job.status == JobStatus.PAUSED:
                return True
            if job.job_id not in self._in_flight_job_ids:
                job.mark_paused("Paused")
                self._queue_cond.notify_all()
                if self._queue_jobs:
                    snapshot_jobs = list(self._queue_jobs)
        if snapshot_jobs is not None:
            self._emit_queue_snapshot(snapshot_jobs, db=self.archive_db)
        return True

    def resume_job(self, job_id: str) -> bool:
        """Resume a paused job with ``continuedl=True`` mid-run or when re-queued."""
        snapshot_jobs: list[DownloadJob] | None = None
        with self._queue_lock:
            job = self._find_job(job_id)
            if job is None or job.is_terminal:
                return False
            self._get_pause_event(job.job_id).clear()
            self._resumed_job_ids.add(job.job_id)
            if isinstance(job.extra, dict):
                job.extra["continuedl"] = True
            self._resumed_jobs_by_url[job.url] = job
            if job.status == JobStatus.PAUSED:
                job.status = JobStatus.QUEUED
                job.status_label = ""
                self._queue_cond.notify_all()
                if self._queue_jobs:
                    snapshot_jobs = list(self._queue_jobs)
        if snapshot_jobs is not None:
            self._emit_queue_snapshot(snapshot_jobs, db=self.archive_db)
        return True

    def pause_all(self) -> int:
        """Pause all non-terminal, non-paused jobs in the current queue."""
        with self._queue_lock:
            candidates = list(self._queue_jobs) if self._queue_jobs else list(self._jobs_by_id.values())
            ids = [j.job_id for j in candidates if not j.is_terminal and j.status != JobStatus.PAUSED]
        count = 0
        for jid in ids:
            if self.pause_job(jid):
                count += 1
        return count

    def resume_all(self) -> int:
        """Resume all paused jobs in the current queue."""
        with self._queue_lock:
            candidates = list(self._queue_jobs) if self._queue_jobs else list(self._jobs_by_id.values())
            ids = [j.job_id for j in candidates if j.status == JobStatus.PAUSED]
        count = 0
        for jid in ids:
            if self.resume_job(jid):
                count += 1
        return count

    def move_job_to_top(self, job_id: str) -> bool:
        """Move a queued/paused non-running job ahead of other pending jobs."""
        snapshot_jobs: list[DownloadJob] | None = None
        with self._queue_lock:
            key = str(job_id or "")
            idx = None
            for i, candidate in enumerate(self._queue_jobs):
                if candidate.job_id == key or candidate.url == key:
                    idx = i
                    break
            if idx is None:
                return False
            job = self._queue_jobs[idx]
            if (
                job.is_terminal
                or job.job_id in self._in_flight_job_ids
                or job.status in (JobStatus.DOWNLOADING, JobStatus.PROCESSING)
            ):
                return False
            target_idx = None
            for i, candidate in enumerate(self._queue_jobs):
                if (
                    not candidate.is_terminal
                    and candidate.job_id not in self._in_flight_job_ids
                    and candidate.status not in (JobStatus.DOWNLOADING, JobStatus.PROCESSING)
                ):
                    target_idx = i
                    break
            if target_idx is None:
                return False
            if idx != target_idx:
                moved = self._queue_jobs.pop(idx)
                if idx < target_idx:
                    target_idx -= 1
                self._queue_jobs.insert(target_idx, moved)
                snapshot_jobs = list(self._queue_jobs)
            self._queue_cond.notify_all()
        if snapshot_jobs is not None:
            self._emit_queue_snapshot(snapshot_jobs, db=self.archive_db)
        return True

    def _build_item_result(self, job: DownloadJob, outcome: str, base_res: dict) -> dict:
        if outcome == "completed":
            res = base_res if isinstance(base_res, dict) else {}
            return {
                "title": res.get("title") or job.title,
                "output_dir": res.get("output_dir") or job.output_dir,
                "final_file": res.get("final_file") or job.final_file,
                "skipped": bool(res.get("skipped", False)),
                "status_label": str(res.get("status_label") or job.status_label or ""),
                "duplicate_policy": str(res.get("duplicate_policy") or ""),
                "duplicate_action": str(res.get("duplicate_action") or ""),
                "error": "",
                "error_code": "",
                "error_title": "",
                "error_recommendation": "",
                "error_action_type": "",
                "job": job.snapshot(),
            }
        return {
            "title": job.title,
            "output_dir": job.output_dir,
            "final_file": job.final_file,
            "skipped": False,
            "status_label": job.status_label,
            "error": job.error,
            "error_code": job.error_code,
            "error_title": job.error_title,
            "error_recommendation": job.error_recommendation,
            "error_action_type": job.error_action_type,
            "job": job.snapshot(),
        }

    def run_queue(self, urls):
        """Process queue items via managed ThreadPoolExecutor; returns (success_count, failure_count)."""
        items = list(urls)
        if load_yt_dlp() is None:
            error_message = "yt-dlp library is missing."
            self._log(f"[ERROR] {error_message}")
            self._error("", error_message)
            return 0, len(items)

        success_count = 0
        failure_count = 0
        format_type = str(self.settings.get("format", "video"))
        max_workers = self._resolve_max_workers(self.settings)

        queue_jobs: list[DownloadJob] = []
        with self._queue_lock:
            for item in items:
                if isinstance(item, DownloadJob):
                    job = item
                else:
                    url_str = str(item)
                    resumed_job = self._resumed_jobs_by_url.pop(url_str, None)
                    if resumed_job is not None:
                        job = resumed_job
                        if job.status == JobStatus.PAUSED:
                            job.status = JobStatus.QUEUED
                            job.status_label = ""
                    else:
                        job = make_job(url_str, self.settings)
                queue_jobs.append(job)
                self.jobs[job.url] = job
                self._jobs_by_id[job.job_id] = job
                self._get_pause_event(job.job_id)
            self._queue_jobs = queue_jobs
            self._in_flight_job_ids.clear()
            self._in_flight_worker_count = 0

        with self._stats_lock:
            self.active_stats.clear()
            self._last_aggregate_emit = 0.0

        def _worker_run(job: DownloadJob, item_index: int, total_count: int, active_db: ArchiveDB):
            self._tls.in_worker = True
            self._tls.current_job = job
            self._tls.last_result = {}
            self._tls.item_index = item_index
            domain_sem = self._get_domain_semaphore(job.url)
            pause_ev = self._get_pause_event(job.job_id)
            acquired = False
            try:
                self._on_item_started(job.url, item_index, total_count)
                if self._on_item_started_cb is not None:
                    self._on_item_started_cb(job.url, item_index, total_count)
                self._log(f"\n--- [Queue {item_index}/{total_count}] Processing {job.url} ---")
                self._emit_aggregate_telemetry(force=True)
                with self._queue_lock:
                    snapshot_copy = list(self._queue_jobs)
                self._emit_queue_snapshot(snapshot_copy, db=active_db)

                while not acquired:
                    if self.cancelled():
                        job.mark_cancelled()
                        self.last_result = {}
                        return "cancelled", {}
                    if pause_ev.is_set():
                        self._pause_job_and_persist(job, db=active_db)
                        self.last_result = {}
                        return "paused", {}
                    acquired = domain_sem.acquire(timeout=0.05)

                pacing_stop = self._wait_for_domain_pacing(job, pause_event=pause_ev, active_db=active_db)
                if pacing_stop is not None:
                    return pacing_stop, {}

                outcome = self._download_job_with_retries(job)
                return outcome, dict(self._tls.last_result or {})
            finally:
                if acquired:
                    domain_sem.release()
                self._remove_active_stat(job.job_id)
                self._emit_aggregate_telemetry(force=True)
                self._tls.in_worker = False
                self._tls.item_index = None

        queued_urls = [j.url for j in queue_jobs]
        if queued_urls:
            self._pacer.register_batch(queued_urls)

        try:
            with self._open_archive_db() as active_db:
                if queue_jobs:
                    self._emit_queue_snapshot(list(queue_jobs), db=active_db)

                cancelled_logged = False
                executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
                active_futures: dict[concurrent.futures.Future, tuple[DownloadJob, str]] = {}
                domain_active_counts: dict[str, int] = {}
                next_start_index = 1
                total_count = len(queue_jobs)

                try:
                    while True:
                        # 1. Reap completed worker futures
                        done_futures = [fut for fut in list(active_futures) if fut.done()]
                        for fut in done_futures:
                            finished_job, finished_domain = active_futures.pop(fut)
                            with self._queue_lock:
                                self._in_flight_job_ids.discard(finished_job.job_id)
                                self._in_flight_worker_count = max(0, self._in_flight_worker_count - 1)
                                cur_dom = domain_active_counts.get(finished_domain, 0)
                                if cur_dom <= 1:
                                    domain_active_counts.pop(finished_domain, None)
                                else:
                                    domain_active_counts[finished_domain] = cur_dom - 1
                                snapshot_copy = list(self._queue_jobs)
                                self._queue_cond.notify_all()

                            outcome, base_res = fut.result()
                            if outcome == "completed":
                                self._resumed_job_ids.discard(finished_job.job_id)
                                self._resumed_jobs_by_url.pop(finished_job.url, None)
                                success_count += 1
                                item_result = self._build_item_result(finished_job, outcome, base_res)
                                self._emit_queue_snapshot(snapshot_copy, db=active_db)
                                _call_with_arity(
                                    self._on_item_finished,
                                    (finished_job.url, True, format_type, dict(item_result)),
                                )
                                if self._on_item_finished_cb is not None:
                                    _call_with_arity(
                                        self._on_item_finished_cb,
                                        (finished_job.url, True, format_type, dict(item_result)),
                                    )
                            elif outcome == "paused":
                                self._emit_queue_snapshot(snapshot_copy, db=active_db)
                            else:
                                self._resumed_job_ids.discard(finished_job.job_id)
                                self._resumed_jobs_by_url.pop(finished_job.url, None)
                                failure_count += 1
                                item_result = self._build_item_result(finished_job, outcome, base_res)
                                self._emit_queue_snapshot(snapshot_copy, db=active_db)
                                _call_with_arity(
                                    self._on_item_finished,
                                    (finished_job.url, False, format_type, dict(item_result)),
                                )
                                if self._on_item_finished_cb is not None:
                                    _call_with_arity(
                                        self._on_item_finished_cb,
                                        (finished_job.url, False, format_type, dict(item_result)),
                                    )

                        if self.cancelled():
                            if not cancelled_logged:
                                self._log("[INFO] Download operation cancelled by user.")
                                cancelled_logged = True
                            if not active_futures:
                                break
                        else:
                            # 2. Dispatch eligible QUEUED jobs up to max_workers and per-domain cap
                            dispatched_batch: list[tuple[DownloadJob, int, str]] = []
                            with self._queue_lock:
                                while (len(active_futures) + len(dispatched_batch)) < max_workers:
                                    chosen: DownloadJob | None = None
                                    chosen_domain = ""
                                    for candidate in self._queue_jobs:
                                        if candidate.status != JobStatus.QUEUED:
                                            continue
                                        if candidate.job_id in self._in_flight_job_ids:
                                            continue
                                        if self._get_pause_event(candidate.job_id).is_set():
                                            candidate.mark_paused("Paused")
                                            continue
                                        dom = _extract_domain_key(candidate.url)
                                        if domain_active_counts.get(dom, 0) < self._per_domain_limit:
                                            chosen = candidate
                                            chosen_domain = dom
                                            break
                                    if chosen is None:
                                        break
                                    idx_num = next_start_index
                                    next_start_index += 1
                                    self._in_flight_job_ids.add(chosen.job_id)
                                    self._in_flight_worker_count += 1
                                    domain_active_counts[chosen_domain] = domain_active_counts.get(chosen_domain, 0) + 1
                                    chosen.mark_downloading(attempt=1)
                                    self.current_job = chosen
                                    self._update_active_stat(chosen.job_id, pct=chosen.progress)
                                    dispatched_batch.append((chosen, idx_num, chosen_domain))

                            for chosen, idx_num, chosen_domain in dispatched_batch:
                                fut = executor.submit(_worker_run, chosen, idx_num, total_count, active_db)
                                active_futures[fut] = (chosen, chosen_domain)

                        if not active_futures:
                            with self._queue_lock:
                                has_pending = any(
                                    j.status == JobStatus.QUEUED
                                    and j.job_id not in self._in_flight_job_ids
                                    and not self._get_pause_event(j.job_id).is_set()
                                    for j in self._queue_jobs
                                )
                            if not has_pending:
                                break
                            continue

                        concurrent.futures.wait(
                            active_futures.keys(),
                            timeout=0.05,
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )
                except BaseException:
                    executor.shutdown(wait=True, cancel_futures=True)
                    raise
                else:
                    executor.shutdown(wait=True)
                    with self._queue_lock:
                        unfinished = [
                            j for j in queue_jobs
                            if j.status in (JobStatus.QUEUED, JobStatus.DOWNLOADING, JobStatus.PAUSED, JobStatus.RETRYING)
                        ]
                        final_snapshot = list(queue_jobs)
                    if unfinished:
                        self._emit_queue_snapshot(final_snapshot, db=active_db)
                    elif active_db is not None and queue_jobs and get_cache_policy().should_persist_history():
                        try:
                            active_db.clear_queue_snapshot()
                        except Exception as exc:
                            logger.warning("Failed clearing queue snapshot: %s", exc)
                finally:
                    with self._queue_lock:
                        self._queue_jobs = []
                        self._in_flight_job_ids.clear()
                        self._in_flight_worker_count = 0
                    with self._stats_lock:
                        self.active_stats.clear()
        finally:
            if queued_urls:
                self._pacer.release_batch(queued_urls)

        return success_count, failure_count

    def _on_item_started(self, url, index, total):
        pass  # overridden by adapters that need per-item start events

    def _on_item_finished(self, url, success, format_type="video", result=None):
        pass  # overridden by adapters that need per-item completion events

    def _on_queue_snapshot(self, jobs: list[DownloadJob]) -> None:
        pass  # overridden by adapters that want queue snapshot notifications

    def _notify_queue_snapshot(self, snapshot_jobs: list[DownloadJob]) -> None:
        self._on_queue_snapshot(snapshot_jobs)
        if self._on_queue_snapshot_cb is not None:
            try:
                self._on_queue_snapshot_cb(snapshot_jobs)
            except Exception as exc:
                logger.warning("Queue snapshot callback failed: %s", exc)

    def _emit_queue_snapshot(self, jobs: list[DownloadJob], db: ArchiveDB | None = None) -> None:
        snapshot_jobs = list(jobs)
        with self._snapshot_lock:
            if db is not None and get_cache_policy().should_persist_history():
                try:
                    db.save_queue_snapshot(snapshot_jobs)
                except Exception as exc:
                    logger.warning("Failed persisting queue snapshot: %s", exc)
        self._notify_queue_snapshot(snapshot_jobs)

    def _pause_job_and_persist(
        self,
        job: DownloadJob,
        status_label: str = "Paused",
        db: ArchiveDB | None = None,
    ) -> None:
        """Persist paused queue state before exposing PAUSED on the live job."""
        target_db = db or self.archive_db
        persist_history = get_cache_policy().should_persist_history()
        snapshot_jobs: list[DownloadJob] = []
        with self._snapshot_lock:
            with self._queue_lock:
                base_jobs = list(self._queue_jobs)
            if base_jobs:
                paused_copy = DownloadJob.from_dict(job.to_dict())
                paused_copy.mark_paused(status_label)
                snapshot_jobs = [paused_copy if j is job else j for j in base_jobs]
                if target_db is not None and persist_history:
                    try:
                        target_db.save_queue_snapshot(snapshot_jobs)
                    except Exception as exc:
                        logger.warning("Failed persisting queue snapshot: %s", exc)
            job.mark_paused(status_label)
        if snapshot_jobs:
            self._notify_queue_snapshot(snapshot_jobs)

    def _download_with_retries(self, url):
        """Retry recoverable failures while preserving the genuine error on failure."""
        settings = dict(self.settings)
        self.last_result = {}

        if self.current_job is not None and self.current_job.url == url:
            job = self.current_job
        else:
            job = make_job(url, settings)
            self.jobs[url] = job
            self._jobs_by_id[job.job_id] = job
            self.current_job = job

        return self._download_job_with_retries(job) == "completed"

    def _download_job_with_retries(self, job: DownloadJob) -> str:
        """Execute one job with retry/fallback/pause handling; returns outcome status."""
        url = job.url
        settings = dict(self.settings)
        self.last_result = {}
        self.current_job = job
        pause_event = self._get_pause_event(job.job_id)

        cookie_fallback_used = False
        subtitle_fallback_used = False
        botcheck_fallback_used = False

        attempt = 1
        retry_count = 0
        last_error: Exception | None = None

        while attempt <= MAX_RETRIES:
            if self.cancelled():
                job.mark_cancelled()
                self.last_result = {}
                self._log("[INFO] Item cancelled.")
                return "cancelled"
            if pause_event.is_set():
                self._pause_job_and_persist(job)
                self.last_result = {}
                self._log(f"[INFO] Paused: {url} ({job.progress:.1f}%)")
                return "paused"

            job.mark_downloading(attempt=attempt)
            try:
                self.process_url(url, settings)
                title = ""
                output_dir = ""
                final_file = ""
                if isinstance(self.last_result, dict):
                    title = str(self.last_result.get("title") or "")
                    output_dir = str(self.last_result.get("output_dir") or "")
                    final_file = str(self.last_result.get("final_file") or "")
                if isinstance(self.last_result, dict) and self.last_result.get("skipped"):
                    job.mark_skipped(
                        status_label=str(self.last_result.get("status_label") or "Skipped (Duplicate)"),
                        final_file=final_file,
                        title=title,
                        output_dir=output_dir,
                    )
                else:
                    job.mark_completed(final_file=final_file, title=title, output_dir=output_dir)
                    self._pacer.record_success(url)
                if isinstance(self.last_result, dict) and self.last_result:
                    self.last_result["job"] = job.snapshot()
                return "completed"
            except DownloadCancelled:
                job.mark_cancelled()
                self.last_result = {}
                self._log("[INFO] Item cancelled.")
                return "cancelled"
            except _JobPaused:
                self._pause_job_and_persist(job)
                self.last_result = {}
                self._log(f"[INFO] Paused: {url} ({job.progress:.1f}%)")
                return "paused"
            except Exception as error:
                if self.cancelled():
                    job.mark_cancelled()
                    self.last_result = {}
                    self._log("[INFO] Item cancelled.")
                    return "cancelled"
                last_error = error
                cooldown_event = None
                if pacer_is_rate_limit_error(error) or looks_like_bot_check(error):
                    cooldown_event = self._pacer.record_rate_limit(
                        url,
                        error=error,
                        on_log=self._emit_pacing_log,
                    )
                if (
                    not cookie_fallback_used
                    and settings.get("cookies_browser") not in (None, "", "None")
                    and looks_like_cookie_database_error(error)
                ):
                    cookie_fallback_used = True
                    settings["cookies_browser"] = "None"
                    self._log(
                        "[WARNING] Browser cookies could not be read; retrying without them. "
                        "Close the browser or use cookies.txt if sign-in is required."
                    )
                    continue
                if (
                    not subtitle_fallback_used
                    and settings.get("embed_subtitles")
                    and looks_like_subtitle_rate_limit(error)
                ):
                    subtitle_fallback_used = True
                    settings["embed_subtitles"] = False
                    self._log(
                        "[WARNING] Subtitle service rate-limited this request; retrying the media without subtitles."
                    )
                    continue
                is_youtube_url = "youtube.com" in url.lower() or "youtu.be" in url.lower()
                is_youtube_403 = is_youtube_url and ("403" in str(error) or "forbidden" in str(error).lower())
                if (
                    not botcheck_fallback_used
                    and settings.get("cookies_browser") in (None, "", "None")
                    and not settings.get("cookies_file")
                    and (looks_like_bot_check(error) or is_youtube_403)
                ):
                    botcheck_fallback_used = True
                    settings["youtube_alt_clients"] = True
                    self._log(
                        "[WARNING] YouTube bot-check / 403 detected; retrying once with alternate "
                        "YouTube client (VisionOS/Web). For reliable access configure browser cookies."
                    )
                    continue
                has_retry_after = bool(cooldown_event is not None and cooldown_event.from_retry_after)
                if (_is_retryable_network_or_rate_error(error) or has_retry_after) and attempt < MAX_RETRIES:
                    retry_count += 1
                    wait_seconds = self._backoff_seconds(retry_count)
                    if has_retry_after and cooldown_event is not None:
                        wait_seconds = max(wait_seconds, cooldown_event.seconds)
                    wait_label = f"{wait_seconds:.1f}s" if wait_seconds % 1 else f"{int(wait_seconds)}s"
                    if _is_rate_limit_error(error) or has_retry_after:
                        self._status(f"Rate limited (HTTP 429); backing off ({attempt}/{MAX_RETRIES})...")
                        self._log(
                            f"[WARNING] Rate limited (HTTP 429). Retrying in {wait_label} "
                            f"({attempt}/{MAX_RETRIES})..."
                        )
                    else:
                        self._status(f"Connection issue; retrying ({attempt}/{MAX_RETRIES})...")
                        self._log(
                            f"[WARNING] Network error. Retrying in {wait_label} "
                            f"({attempt}/{MAX_RETRIES})..."
                        )
                    if not self._sleep(wait_seconds):
                        if pause_event.is_set():
                            self._pause_job_and_persist(job)
                            self.last_result = {}
                            self._log(f"[INFO] Paused: {url} ({job.progress:.1f}%)")
                            return "paused"
                        job.mark_cancelled()
                        self.last_result = {}
                        self._log("[INFO] Item cancelled.")
                        return "cancelled"
                    attempt += 1
                    continue
                break

        if self.cancelled():
            job.mark_cancelled()
            self.last_result = {}
            self._log("[INFO] Item cancelled.")
            return "cancelled"

        err_msg = str(last_error) if last_error is not None else "Download failed"
        err_details = classify_error(last_error if last_error is not None else err_msg, context=url)
        job.mark_failed(
            err_msg,
            error_code=err_details.code,
            error_title=err_details.title,
            error_recommendation=err_details.recommendation,
            error_action_type=err_details.action_type or "",
        )
        self.last_result = {}
        self._log(
            f"[ERROR] [{err_details.code}] Failed {url}: "
            f"{sanitize_log_text(explain_download_error(last_error or err_msg))}"
        )
        self._error(url, err_msg)
        return "failed"

    def get_ytdlp_flags(self) -> list[str]:
        """Return CLI-equivalent yt-dlp flags for the active cache policy."""
        return build_ytdlp_cli_flags()

    def build_ytdlp_options(
        self,
        url: str = "",
        settings: dict | None = None,
        *,
        output_dir: str | None = None,
        target_ext: str | None = None,
        job_temp_dir: str = "",
        progress_hook=None,
    ) -> dict:
        """Build and return the yt-dlp options dictionary for a URL and settings."""
        cfg = dict(self.settings if settings is None else settings)
        resolved_output_dir = output_dir or cfg.get("output_dir") or get_default_output_dir()
        is_audio = cfg.get("format") == "audio"
        resolved_ext = target_ext or _resolve_target_ext(cfg.get("output_format"), is_audio=is_audio)
        if not resolved_ext:
            resolved_ext = "mp3" if is_audio else "mp4"

        policy = get_cache_policy()
        resolved_temp_dir = job_temp_dir
        if not resolved_temp_dir and policy.is_private():
            dl_tmp_root = Path(policy.get_temp_dir("ggu_dl_"))
            dl_tmp_root.mkdir(parents=True, exist_ok=True)
            resolved_temp_dir = str(dl_tmp_root / f".ggu_work_{os.getpid()}_{uuid.uuid4().hex[:8]}")

        shorts_filter = normalize_shorts_filter(cfg.get("shorts_filter", "all"))
        ydl_opts: dict = {
            "outtmpl": output_template(cfg, resolved_output_dir, resolved_ext),
            "noplaylist": cfg.get("single_only", True),
            "quiet": True,
            "no_warnings": False,
            "age_limit": 99,
            "logger": YTDLPEventLogger(self._log),
            "retries": MAX_RETRIES,
            "fragment_retries": MAX_RETRIES,
            "file_access_retries": MAX_RETRIES,
            "concurrent_fragment_downloads": 4,
            "postprocessors": [],
        }
        if progress_hook is not None:
            ydl_opts["progress_hooks"] = [progress_hook]
        if cfg.get("continuedl"):
            ydl_opts["continuedl"] = True

        ratelimit_bps = compute_worker_ratelimit(
            cfg.get("speed_limit_kbps", 0),
            self._current_active_worker_count(),
        )
        if ratelimit_bps is not None:
            ydl_opts["ratelimit"] = ratelimit_bps
        shorts_match_filter = _make_shorts_match_filter(shorts_filter)
        if shorts_match_filter is not None:
            ydl_opts["match_filter"] = shorts_match_filter
        if resolved_temp_dir:
            ydl_opts["paths"] = {"home": resolved_output_dir, "temp": resolved_temp_dir}

        js_runtimes = _collect_js_runtimes()
        if js_runtimes:
            ydl_opts["js_runtimes"] = js_runtimes
        ydl_opts["remote_components"] = ["ejs:github"]
        _apply_impersonate_opts(ydl_opts)
        if cfg.get("youtube_alt_clients"):
            ydl_opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = [
                "visionos", "web",
            ]
        if url:
            _inject_domain_auth(ydl_opts, url, log=self._log)

        _apply_cookies_and_proxy(ydl_opts, cfg, policy=policy)
        apply_sponsorblock_and_chapter_opts(ydl_opts, cfg)
        apply_cache_policy_ytdlp_opts(ydl_opts, policy=policy)
        self._apply_domain_pacing_ytdlp_opts(ydl_opts, url, cfg)
        return ydl_opts

    def process_url(self, url, settings):
        """Download and post-process one URL with the given flat settings dict."""
        self._tls._verified_probe = None
        output_dir = settings.get("output_dir") or get_default_output_dir()
        os.makedirs(output_dir, exist_ok=True)
        is_audio = settings.get("format") == "audio"
        target_ext = _resolve_target_ext(settings.get("output_format"), is_audio=is_audio)
        if not target_ext:
            raise ValueError("Choose a valid output format before downloading.")

        yt_dlp_mod = load_yt_dlp()
        if not yt_dlp_mod:
            raise RuntimeError("yt-dlp library is missing.")

        policy = get_cache_policy()
        job = self.current_job if (self.current_job is not None and self.current_job.url == url) else None
        pause_event = self._get_pause_event(job.job_id) if job is not None else None
        stats_key = job.job_id if job is not None else url
        item_index = getattr(self._tls, "item_index", None)
        last_emit = [0.0]
        last_snapshot = [0.0]
        disk_state = {"checked": False, "needs_conversion": False}

        def progress_hook(d):
            if self.cancelled():
                raise DownloadCancelled("Download cancelled by user")
            if pause_event is not None and pause_event.is_set():
                raise _JobPaused("Download paused by user")
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                speed = d.get("speed") or 0
                eta = d.get("eta") or 0
                percent = (downloaded / total * 100.0) if total > 0 else 0.0

                # Update thread-safe per-job telemetry immediately so aggregate stats stay fresh.
                self._update_active_stat(
                    stats_key,
                    speed_bps=speed,
                    downloaded_bytes=downloaded,
                    total_bytes=total,
                    pct=percent,
                )

                # yt-dlp fires this per fragment/chunk; cap UI updates at ~10 Hz
                now = time.monotonic()
                if now - last_emit[0] < 0.1:
                    return
                last_emit[0] = now
                if total and not disk_state["checked"]:
                    # First time the real size is known: compare against free space.
                    disk_state["checked"] = True
                    multiplier = 2.15 if disk_state["needs_conversion"] else 1.15
                    required_bytes = int(total * multiplier) + (64 << 20)
                    free = None
                    try:
                        import shutil
                        free = shutil.disk_usage(output_dir).free
                    except Exception as disk_err:
                        logger.warning("Disk pre-flight check failed for %s: %s", output_dir, disk_err)
                        self._log(f"[WARNING] Disk pre-flight check failed: {disk_err}")
                    if free is not None:
                        msg = self._disk_guard_message(free, required_bytes)
                        if msg:
                            raise OSError(msg)

                rate_str = format_rate(speed)
                transferred_str = f"{format_bytes(downloaded)} / {format_bytes(total)}" if total else format_bytes(downloaded)
                eta_str = format_eta_clean(eta)
                if job is not None:
                    job.progress = percent
                    job.speed = rate_str
                    job.transferred = transferred_str
                    job.eta = eta_str
                progress_payload = {
                    "job_id": job.job_id if job is not None else "",
                    "url": url,
                    "status": "Downloading...",
                    "progress": percent,
                    "download_rate": rate_str,
                    "upload_rate": "0 B/s",
                    "transferred": transferred_str,
                    "eta": eta_str,
                }
                if item_index is not None:
                    progress_payload["item_index"] = item_index
                self._progress(progress_payload)
                self._emit_aggregate_telemetry()
                if self._queue_jobs and (now - last_snapshot[0] >= 2.0):
                    last_snapshot[0] = now
                    with self._queue_lock:
                        snap_copy = list(self._queue_jobs)
                    self._emit_queue_snapshot(snap_copy, db=self.archive_db)
            elif status == "finished":
                if job is not None:
                    job.mark_processing()
                self._log("[INFO] Primary download complete. Finalizing media file...")

        job_temp_dir = ""
        if job is not None:
            with self._queue_lock:
                job_temp_dir = self._paused_temp_dirs.get(job.job_id, "")
        if not job_temp_dir:
            if policy.is_private():
                dl_tmp_root = Path(policy.get_temp_dir("ggu_dl_"))
                dl_tmp_root.mkdir(parents=True, exist_ok=True)
                job_temp_dir = str(dl_tmp_root / f".ggu_work_{os.getpid()}_{uuid.uuid4().hex[:8]}")
            elif output_dir and os.path.isdir(output_dir):
                job_temp_dir = os.path.join(
                    output_dir,
                    f".ggu_work_{os.getpid()}_{uuid.uuid4().hex[:8]}",
                )
            if job is not None and job_temp_dir:
                with self._queue_lock:
                    self._paused_temp_dirs[job.job_id] = job_temp_dir
        if job_temp_dir:
            os.makedirs(job_temp_dir, exist_ok=True)

        is_resumed = bool(
            settings.get("continuedl")
            or (
                job is not None
                and (
                    job.job_id in self._resumed_job_ids
                    or (isinstance(job.extra, dict) and job.extra.get("continuedl"))
                    or job.progress > 0
                )
            )
        )

        shorts_filter = normalize_shorts_filter(settings.get("shorts_filter", "all"))
        ydl_opts = {
            "outtmpl": output_template(settings, output_dir, target_ext),
            "progress_hooks": [progress_hook],
            "noplaylist": settings.get("single_only", True),
            "quiet": True,
            "no_warnings": False,
            "age_limit": 99,
            "logger": YTDLPEventLogger(self._log),
            "retries": MAX_RETRIES,
            "fragment_retries": MAX_RETRIES,
            "file_access_retries": MAX_RETRIES,
            "concurrent_fragment_downloads": 4,
            "postprocessors": [],
        }
        if is_resumed:
            ydl_opts["continuedl"] = True
        ratelimit_bps = compute_worker_ratelimit(
            settings.get("speed_limit_kbps", 0),
            self._current_active_worker_count(),
        )
        if ratelimit_bps is not None:
            ydl_opts["ratelimit"] = ratelimit_bps
        shorts_match_filter = _make_shorts_match_filter(shorts_filter)
        if shorts_match_filter is not None:
            ydl_opts["match_filter"] = shorts_match_filter
        if job_temp_dir:
            ydl_opts["paths"] = {"home": output_dir, "temp": job_temp_dir}

        js_runtimes = _collect_js_runtimes()
        if js_runtimes:
            ydl_opts["js_runtimes"] = js_runtimes

        ydl_opts["remote_components"] = ["ejs:github"]

        _apply_impersonate_opts(ydl_opts)
        if settings.get("youtube_alt_clients"):
            # Alternate clients visionos/web provide the full 4K/2K/1080p/720p stream
            # catalog while bypassing standard browser bot-checks.
            ydl_opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = [
                "visionos", "web",
            ]

        # Automatic DPAPI Account & Session Injection for current target URL
        _inject_domain_auth(ydl_opts, url, log=self._log)

        # User-configured FFmpeg path takes priority over bundled defaults.
        # Rely exclusively on yt-dlp's ffmpeg_location instead of mutating os.environ["PATH"].
        user_ffmpeg = settings.get("ffmpeg_path") or ""
        if user_ffmpeg and os.path.exists(user_ffmpeg):
            target_ffmpeg_dir = user_ffmpeg if os.path.isdir(user_ffmpeg) else os.path.dirname(user_ffmpeg)
        else:
            ffmpeg_dir = get_default_ffmpeg_dir()
            ffmpeg_path = get_default_ffmpeg_path()
            ffmpeg_bin = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
            if ffmpeg_dir and os.path.isdir(ffmpeg_dir) and os.path.exists(os.path.join(ffmpeg_dir, ffmpeg_bin)):
                target_ffmpeg_dir = ffmpeg_dir
            elif ffmpeg_path and os.path.exists(ffmpeg_path):
                target_ffmpeg_dir = os.path.dirname(ffmpeg_path)
            else:
                target_ffmpeg_dir = None

        if target_ffmpeg_dir:
            ydl_opts["ffmpeg_location"] = target_ffmpeg_dir
            ffprobe_bin = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
            ffprobe_status = "(ffmpeg & ffprobe)" if os.path.exists(os.path.join(target_ffmpeg_dir, ffprobe_bin)) else "(ffmpeg)"
            self._log(f"[INFO] Using FFmpeg directory: {target_ffmpeg_dir} {ffprobe_status}")
        else:
            self._log("[WARNING] FFmpeg binary not found! Video merging and container conversion may be limited.")

        # Cookies and proxy configuration (staged in temp dir when Private Mode is active)
        _apply_cookies_and_proxy(ydl_opts, settings, policy=policy)
        staged_cookie_path = (
            ydl_opts.get("cookiefile")
            if policy.is_private() and ydl_opts.get("cookiefile") != settings.get("cookies_file")
            else ""
        )
        apply_cache_policy_ytdlp_opts(ydl_opts, policy=policy)
        self._apply_domain_pacing_ytdlp_opts(ydl_opts, url, settings)

        # Subtitles configuration
        if settings.get("embed_subtitles"):
            ydl_opts["writesubtitles"] = True
            if settings.get("auto_subtitles"):
                ydl_opts["writeautomaticsub"] = True
            sub_langs = [s.strip() for s in settings.get("subtitle_langs", "en").split(",") if s.strip()]
            ydl_opts["subtitleslangs"] = sub_langs or ["en"]
            ydl_opts["postprocessors"].append({"key": "FFmpegEmbedSubtitle"})

        # Metadata, chapter & thumbnail embedding
        if settings.get("embed_metadata", True):
            ydl_opts["postprocessors"].append({
                "key": "FFmpegMetadata",
                "add_chapters": _coerce_bool(settings.get("embed_chapters", True), True),
                "add_metadata": True,
            })
        if settings.get("embed_thumbnail"):
            ydl_opts["writethumbnail"] = True
            ydl_opts["postprocessors"].append({"key": "FFmpegThumbnailsConvertor", "format": "jpg"})
            ydl_opts["postprocessors"].append({"key": "EmbedThumbnail"})

        apply_sponsorblock_and_chapter_opts(ydl_opts, settings)

        # Live stream option
        if settings.get("live_start_from_beginning"):
            ydl_opts["live_from_start"] = True

        # Timestamp Cutter: prefer yt-dlp download_ranges so thumbnail/subtitle/metadata
        # postprocessors are never given -ss/-to, and never double-trim custom PPs.
        start_time_str = settings.get("start_time")
        end_time_str = settings.get("end_time")
        raw_start = str(start_time_str).strip() if start_time_str is not None else ""
        raw_end = str(end_time_str).strip() if end_time_str is not None else ""
        from ..services.probe import parse_time_str_to_seconds
        start_sec = parse_time_str_to_seconds(raw_start) if raw_start else None
        end_sec = parse_time_str_to_seconds(raw_end) if raw_end else None
        if raw_start and start_sec is None:
            raise ValueError(
                f"Invalid Timestamp Cutter start time '{raw_start}'. "
                "Use formats like '00:10', '1:30', or '90s'."
            )
        if raw_end and end_sec is None:
            raise ValueError(
                f"Invalid Timestamp Cutter end time '{raw_end}'. "
                "Use formats like '00:25', '2:00', or '120s'."
            )
        trim_args: list[str] = []
        if start_sec is not None or end_sec is not None:
            s_val = start_sec if start_sec is not None else 0.0
            e_val = end_sec if end_sec is not None else None
            if e_val is not None and e_val <= s_val:
                raise ValueError("Timestamp Cutter end time must be after start time.")
            range_func = getattr(getattr(yt_dlp_mod, "utils", None), "download_range_func", None)
            if range_func is not None:
                ydl_opts["download_ranges"] = range_func(
                    None,
                    [(s_val, e_val if e_val is not None else float("inf"))],
                )
                ydl_opts["force_keyframes_at_cuts"] = True
            else:
                if s_val > 0:
                    trim_args.extend(["-ss", str(s_val)])
                if e_val is not None:
                    trim_args.extend(["-to", str(e_val)])
            self._log(
                f"[INFO] Video Timestamp Cutter active: Clipping range "
                f"[{start_time_str or '00:00'} -> {end_time_str or 'END'}]"
            )

        # Format & Quality selection
        force_reencode = _coerce_bool(settings.get("force_reencode"), False)
        exact_format_id = settings.get("exact_format_id")
        if exact_format_id:
            ydl_opts["format"] = exact_format_id
        elif is_audio:
            ydl_opts["format"] = "bestaudio[protocol^=http]/bestaudio/best"
            ydl_opts["format_sort"] = ["abr", "quality", "proto:https:m3u8"]
        else:
            quality = settings.get("quality", "Best available")
            height = HEIGHT_MAP.get(quality)
            if height:
                ydl_opts["format"] = (
                    f"bestvideo[height={height}]+bestaudio[protocol^=http]"
                    f"/bestvideo[height={height}]+bestaudio"
                    f"/bestvideo[height<={height}]+bestaudio[protocol^=http]"
                    f"/bestvideo[height<={height}]+bestaudio"
                    f"/bestvideo[width<={height}]+bestaudio[protocol^=http]"
                    f"/bestvideo[width<={height}]+bestaudio"
                    f"/best[height<={height}]"
                    f"/bestvideo+bestaudio[protocol^=http]"
                    f"/bestvideo+bestaudio"
                    f"/best"
                )
                base_sort = [f"res:{height}", "fps", "codec:av01:vp9:h264", "proto:https:m3u8"]
            else:
                ydl_opts["format"] = (
                    "bestvideo+bestaudio[protocol^=http]"
                    "/bestvideo+bestaudio"
                    "/best"
                )
                base_sort = ["res", "fps", "codec:av01:vp9:h264", "proto:https:m3u8"]
            ydl_opts["format_sort"] = _resolve_video_format_sort(
                settings,
                target_ext=target_ext,
                force_reencode=force_reencode,
                base_sort=base_sort,
            )

        # Local output conversion. Audio uses the custom converter so every UI
        # target (including OGG, WMA, and AIFF) is handled consistently.
        if is_audio:
            audio_args = audio_conversion_args(settings, target_ext)
            raw_video_args = []
            video_args = []
        else:
            raw_video_args = video_conversion_args(settings, target_ext)
            video_args = list(raw_video_args)
            ydl_opts["merge_output_format"] = (
                target_ext if target_ext in ("mp4", "mkv", "webm", "ogv", "flv", "avi", "mpeg", "mov", "m4v", "ts", "3gp") else "mkv"
            )

        disk_state["needs_conversion"] = bool(is_audio or force_reencode or raw_video_args or trim_args)
        duplicate_policy = str(settings.get("duplicate_policy") or "skip").strip().lower()
        started_at = time.time()
        job_track_id = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
        paused_flag = False
        try:
            with self._open_archive_db() as active_db:
                with _track_ytdlp_ffmpeg_processes(yt_dlp_mod, job_track_id, cancel_check=self.cancelled):
                    with yt_dlp_mod.YoutubeDL(ydl_opts) as ydl:
                        _attach_mp4_year_metadata_normalizer(ydl, target_ext)
                        video_pp_added = False
                        _add_pp = getattr(ydl, "add_post_processor", None)
                        if is_audio:
                            pp_kwargs = {"trim_args": trim_args} if trim_args else {}
                            audio_pp = FFmpegCustomAudioConvertPP(ydl, target_ext, audio_args, **pp_kwargs)
                            if force_reencode:
                                audio_pp._is_passthrough = lambda *_args, **_kwargs: False
                            if callable(_add_pp):
                                _add_pp(audio_pp)
                        else:
                            video_codec_pref = str(settings.get("video_codec", "Auto") or "Auto").strip().lower()
                            needs_video_pp = bool(
                                video_args
                                or trim_args
                                or force_reencode
                                or video_codec_pref not in ("", "auto")
                                or target_ext != "mp4"
                            )
                            pp_kwargs = _build_reencode_pp_kwargs(
                                FFmpegCustomReencodePP,
                                trim_args=trim_args,
                                force_reencode=force_reencode,
                                video_codec=str(settings.get("video_codec", "Auto") or "Auto"),
                                settings=settings,
                                device_id=settings.get("converter_device"),
                                ffmpeg_path=user_ffmpeg or target_ffmpeg_dir or "",
                            )
                            if needs_video_pp and callable(_add_pp):
                                _add_pp(FFmpegCustomReencodePP(ydl, target_ext, video_args, **pp_kwargs))
                                video_pp_added = True

                        can_pre_extract = callable(getattr(ydl, "prepare_filename", None))
                        if can_pre_extract:
                            if self.cancelled():
                                raise DownloadCancelled("Download cancelled by user")
                            if pause_event is not None and pause_event.is_set():
                                raise _JobPaused("Download paused by user")
                            pre_info = ydl.extract_info(url, download=False)
                            if not is_audio and isinstance(pre_info, dict):
                                extract_codecs_fn = getattr(conversion_options, "_extract_codecs_from_info", None)
                                pre_v, pre_a, pre_no_audio = (
                                    extract_codecs_fn(pre_info)
                                    if callable(extract_codecs_fn)
                                    else ("", "", False)
                                )
                                supported_v = CONTAINER_SUPPORTED_VIDEO_CODECS.get(target_ext)
                                supported_a = getattr(conversion_options, "CONTAINER_SUPPORTED_AUDIO_CODECS", {}).get(target_ext)
                                v_merge_ok = (
                                    (supported_v is None or len(supported_v) > 0)
                                    and bool(pre_v)
                                    and (supported_v is None or pre_v in supported_v)
                                )
                                a_merge_ok = (
                                    pre_no_audio
                                    or not pre_a
                                    or supported_a is None
                                    or pre_a in supported_a
                                )
                                if (
                                    (target_ext not in {"mp4", "mkv"} and not (v_merge_ok and a_merge_ok))
                                    or (
                                        target_ext == "mp4"
                                        and ((pre_v and not v_merge_ok) or (pre_a and not pre_no_audio and not a_merge_ok))
                                    )
                                ):
                                    ydl_opts["merge_output_format"] = "mkv"
                                    for attr_name in ("params", "options"):
                                        container = getattr(ydl, attr_name, None)
                                        if isinstance(container, dict):
                                            container["merge_output_format"] = "mkv"
                                    if not video_pp_added and callable(_add_pp):
                                        _add_pp(FFmpegCustomReencodePP(ydl, target_ext, video_args, **pp_kwargs))
                                        video_pp_added = True
                            playlist_items = _estimate_playlist_item_count(pre_info)
                            if playlist_items > 1:
                                sleep_updates = self._pacer.get_ytdlp_sleep_opts(
                                    url,
                                    batch_count=self._resolve_domain_batch_count(
                                        url,
                                        settings,
                                        extra_count=playlist_items,
                                    ),
                                    mode=self._resolve_batch_pacing_mode(settings),
                                )
                                if sleep_updates:
                                    ydl_opts.update(sleep_updates)
                                    for attr_name in ("params", "options"):
                                        container = getattr(ydl, attr_name, None)
                                        if isinstance(container, dict):
                                            container.update(sleep_updates)
                            if isinstance(pre_info, dict) and pre_info.get("_type", "video") == "video":
                                ext_name, vid_id, _fmt_id, inc_height, inc_abr = self._extract_media_metadata(
                                    pre_info,
                                    is_audio=is_audio,
                                )
                                media_key = build_media_key(ext_name, vid_id, url)
                                existing = active_db.lookup(media_key) if active_db is not None else None
                                prepared_name = ydl.prepare_filename(pre_info)
                                target_path: Path | None = None
                                if prepared_name:
                                    prep_path = Path(prepared_name)
                                    target_path = prep_path.with_suffix(f".{target_ext}") if target_ext else prep_path

                                decision = evaluate_duplicate_policy(
                                    duplicate_policy,
                                    existing,
                                    target_path=target_path,
                                    new_height=inc_height,
                                    new_abr=inc_abr,
                                )
                                if not decision.should_download:
                                    resolved_title = str(pre_info.get("title") or "").strip()
                                    resolved_file = str(
                                        decision.resolved_path
                                        or (existing.file_path if existing else "")
                                    )
                                    self._log(f"[INFO] {decision.log_message}")
                                    self._status(decision.status_text)
                                    self._progress({
                                        "status": decision.status_text,
                                        "progress": 100.0,
                                        "download_rate": "0 B/s",
                                        "upload_rate": "0 B/s",
                                        "transferred": "0 B",
                                        "eta": "—",
                                    })
                                    if job is not None:
                                        job.mark_skipped(
                                            status_label=decision.status_text,
                                            final_file=resolved_file,
                                            title=resolved_title,
                                            output_dir=output_dir,
                                        )
                                    self.last_result = {
                                        "title": resolved_title,
                                        "output_dir": output_dir,
                                        "final_file": resolved_file,
                                        "skipped": True,
                                        "status_label": decision.status_text,
                                        "duplicate_policy": duplicate_policy,
                                        "duplicate_action": decision.action,
                                        "job": (
                                            job.snapshot()
                                            if job is not None
                                            else make_job(url, settings, title=resolved_title).snapshot()
                                        ),
                                    }
                                    return

                                if decision.log_message:
                                    self._log(f"[INFO] {decision.log_message}")
                                if decision.overwrites:
                                    ydl_opts["overwrites"] = True
                                    if isinstance(getattr(ydl, "params", None), dict):
                                        ydl.params["overwrites"] = True
                                    if isinstance(getattr(ydl, "options", None), dict):
                                        ydl.options["overwrites"] = True
                                if decision.action == "rename" and decision.resolved_path is not None:
                                    new_outtmpl = str(decision.resolved_path.with_suffix(".%(ext)s"))
                                    if isinstance(ydl_opts.get("outtmpl"), dict):
                                        ydl_opts["outtmpl"]["default"] = new_outtmpl
                                    else:
                                        ydl_opts["outtmpl"] = new_outtmpl
                                    for attr_name in ("params", "options"):
                                        container = getattr(ydl, attr_name, None)
                                        if isinstance(container, dict):
                                            if isinstance(container.get("outtmpl"), dict):
                                                container["outtmpl"]["default"] = new_outtmpl
                                            else:
                                                container["outtmpl"] = new_outtmpl

                        if self.cancelled():
                            raise DownloadCancelled("Download cancelled by user")
                        if pause_event is not None and pause_event.is_set():
                            raise _JobPaused("Download paused by user")
                        info = ydl.extract_info(url, download=True)
                        if self.cancelled():
                            raise DownloadCancelled("Download cancelled by user")

                protected_paths: list[str] = []
                job_stems: set[str] = set()

                def _record_job_path(candidate):
                    if not isinstance(candidate, str) or not candidate:
                        return
                    base = os.path.basename(candidate)
                    if base:
                        raw_stem = os.path.splitext(base)[0].casefold()
                        if raw_stem:
                            job_stems.add(raw_stem)
                        norm_stem = _extract_sidecar_stem(base)
                        if norm_stem:
                            job_stems.add(norm_stem)
                    if os.path.isfile(candidate) and candidate not in protected_paths:
                        protected_paths.append(candidate)

                if isinstance(info, dict):
                    info_items = [info]
                    if isinstance(info.get("entries"), (list, tuple)):
                        info_items.extend(entry for entry in info["entries"] if isinstance(entry, dict))
                    for item_info in info_items:
                        for key in ("filepath", "_filename"):
                            _record_job_path(item_info.get(key))
                        for item in item_info.get("requested_downloads") or []:
                            if isinstance(item, dict):
                                _record_job_path(item.get("filepath"))
                                _record_job_path(item.get("_filename"))
                        for source, destination in (item_info.get("__files_to_move") or {}).items():
                            _record_job_path(destination)
                            _record_job_path(source)
                        for chapter in item_info.get("chapters") or []:
                            if isinstance(chapter, dict):
                                _record_job_path(chapter.get("filepath"))

                final_file = self._resolve_final_file(info, output_dir, started_at, target_ext)
                if final_file:
                    _record_job_path(final_file)
                elif (
                    shorts_filter != "all"
                    and isinstance(info, dict)
                    and (
                        info.get("__write_download_archive") == "ignore"
                        or (
                            info.get("_type") == "playlist"
                            and not any(
                                isinstance(e, dict) and (e.get("filepath") or e.get("_filename"))
                                for e in (info.get("entries") or [])
                            )
                        )
                    )
                ):
                    resolved_title = str(info.get("title") or "").strip()
                    skip_label = f"Filtered ({shorts_filter})"
                    self._log(f"[INFO] No matching media downloaded for {url} ({skip_label}).")
                    self._status(skip_label)
                    if job is not None:
                        job.mark_skipped(
                            status_label=skip_label,
                            final_file="",
                            title=resolved_title,
                            output_dir=output_dir,
                        )
                    self.last_result = {
                        "title": resolved_title,
                        "output_dir": output_dir,
                        "final_file": "",
                        "skipped": True,
                        "status_label": skip_label,
                        "job": (
                            job.snapshot()
                            if job is not None
                            else make_job(url, settings, title=resolved_title).snapshot()
                        ),
                    }
                    return

                if settings.get("clean_sidecars", True):
                    try:
                        sig = inspect.signature(clean_video_sidecars)
                        params = sig.parameters
                        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                        clean_kwargs = {}
                        if "protected_paths" in params or has_varkw:
                            clean_kwargs["protected_paths"] = protected_paths
                        if "allowed_stems" in params or has_varkw:
                            clean_kwargs["allowed_stems"] = job_stems
                        if "include_active_parts" in params or has_varkw:
                            clean_kwargs["include_active_parts"] = bool(job_stems)
                        if "owner_pid" in params or has_varkw:
                            clean_kwargs["owner_pid"] = os.getpid()
                        clean_video_sidecars(output_dir, started_at, target_ext, **clean_kwargs)
                    except (ValueError, TypeError):
                        clean_video_sidecars(output_dir, started_at, target_ext)

                if self.cancelled():
                    raise DownloadCancelled("Download cancelled by user")
                self._verify_integrity(final_file, ffmpeg_path=user_ffmpeg)

                resolved_title = str(info.get("title") or "").strip() if isinstance(info, dict) else ""
                ext_name, vid_id, format_id, resolved_height, resolved_abr = self._extract_media_metadata(
                    info,
                    is_audio=is_audio,
                )
                media_key = build_media_key(ext_name, vid_id, url)
                filesize_bytes = 0
                if final_file and os.path.isfile(final_file):
                    try:
                        filesize_bytes = int(os.path.getsize(final_file))
                    except OSError:
                        filesize_bytes = 0
                if active_db is not None and policy.should_persist_history():
                    try:
                        active_db.record_download(
                            ArchivedRecord(
                                media_key=media_key,
                                extractor=ext_name,
                                video_id=vid_id,
                                url=url,
                                title=resolved_title or url,
                                file_path=final_file or "",
                                format_id=format_id,
                                height=resolved_height,
                                abr=resolved_abr,
                                ext=target_ext,
                                filesize_bytes=filesize_bytes,
                            )
                        )
                    except Exception as exc:
                        logger.warning("Failed recording download to archive DB: %s", exc)

                if job is not None:
                    job.title = resolved_title or job.title
                    job.output_dir = output_dir
                    job.final_file = final_file or ""
                self.last_result = {
                    "title": resolved_title,
                    "output_dir": output_dir,
                    "final_file": final_file or "",
                    "skipped": False,
                    "status_label": "",
                    "job": job.snapshot() if job is not None else make_job(url, settings, title=resolved_title).snapshot(),
                }

                self._report_selected_format(info, settings, target_ext, final_file)
                self._log(f"[SUCCESS] Successfully processed: {url}")
        except _JobPaused:
            paused_flag = True
            raise
        finally:
            self._tls._verified_probe = None
            _clear_job_ffmpeg_pids(job_track_id)
            self._remove_active_stat(stats_key)
            if staged_cookie_path and os.path.isfile(staged_cookie_path):
                try:
                    os.remove(staged_cookie_path)
                except OSError:
                    pass
            if not paused_flag:
                if job is not None:
                    with self._queue_lock:
                        self._paused_temp_dirs.pop(job.job_id, None)
                if job_temp_dir and os.path.isdir(job_temp_dir):
                    shutil.rmtree(job_temp_dir, ignore_errors=True)

    def _report_selected_format(self, info, settings, target_ext, final_file=""):
        """Make actual source and final conversion choices visible in the log."""
        if not isinstance(info, dict):
            return
        selected = info.get("requested_formats") or [info]
        stream_details = []
        selected_heights = []
        for item in selected:
            if not isinstance(item, dict):
                continue
            height = item.get("height")
            if height:
                selected_heights.append(height)
            role = "video" if item.get("vcodec") not in (None, "none") else "audio"
            resolution = item.get("resolution") or (f"{height}p" if height else "audio")
            codec = item.get("vcodec") if role == "video" else item.get("acodec")
            stream_details.append(
                f"{role}: id={item.get('format_id', '?')}, ext={item.get('ext', '?')}, "
                f"resolution={resolution}, codec={codec}"
            )
        if stream_details:
            self._log("[FORMAT] Selected source " + " | ".join(stream_details))
        requested_height = HEIGHT_MAP.get(settings.get("quality"))
        if requested_height and selected_heights:
            actual_height = max(selected_heights)
            available = sorted(
                {int(f.get("height")) for f in (info.get("formats") or [])
                 if isinstance(f, dict) and f.get("height")}
            )
            if actual_height < requested_height:
                closest = max([h for h in available if h <= requested_height], default=None)
                self._log(
                    f"[WARNING] Requested {requested_height}p; source only provided {actual_height}p. "
                    "The highest accessible lower-quality stream was used."
                )
                if available:
                    closest_label = f"{closest}p" if closest is not None else "N/A"
                    self._log(
                        f"[FORMAT] Available heights: {', '.join(map(str, available))}. "
                        f"Closest match to your request: {closest_label}"
                    )
            elif actual_height > requested_height:
                self._log(
                    f"[WARNING] Requested {requested_height}p was unavailable; "
                    f"fallback selected {actual_height}p instead."
                )
        conversion_resolution = settings.get("conversion_resolution", "Source")
        if conversion_resolution != "Source":
            self._log(
                f"[FORMAT] Final output is intentionally scaled to {conversion_resolution}."
            )
        self._log(f"[FORMAT] Final container target: {target_ext.upper()}")
        if final_file and os.path.isfile(final_file):
            try:
                probe = self._take_verified_probe(final_file)
                if probe is None:
                    ffprobe_exe = self._resolve_ffprobe_path(settings.get("ffmpeg_path", ""))
                    probe = self._call_probe_media_file(final_file, ffprobe_path=ffprobe_exe)
                if isinstance(probe, dict) and probe.get("success"):
                    v_streams = probe.get("video_streams") or []
                    a_streams = probe.get("audio_streams") or []
                    w = probe.get("width") or (v_streams[0].get("width") if v_streams else None)
                    h = probe.get("height") or (v_streams[0].get("height") if v_streams else None)
                    vc = probe.get("video_codec") or (v_streams[0].get("codec_name") if v_streams else None)
                    ac = probe.get("audio_codec") or (a_streams[0].get("codec_name") if a_streams else None)
                    if w and h:
                        self._log(f"[FORMAT] Verified output file on disk: {w}x{h} ({h}p), video={vc}, audio={ac}")
            except Exception as exc:
                logger.warning("Could not probe final output %s: %s", final_file, exc)
                self._log(f"[WARNING] Could not probe final output metadata: {exc}")
