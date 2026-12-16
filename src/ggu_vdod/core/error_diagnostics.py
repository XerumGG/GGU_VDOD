"""Headless error diagnostics classifier with root causes, recovery actions, and technical metadata."""

from __future__ import annotations

import re
import traceback
from dataclasses import dataclass, field
from typing import Any

from ..auth.sanitizer import sanitize_log_text
from ..services.network import (
    _AGE_RESTRICTED_PHRASES,
    _BOT_CHECK_CORE_PHRASES,
    _COOKIE_DB_ERROR_PHRASES,
    _GEO_BLOCK_PHRASES,
    _PRIVATE_CONTENT_PHRASES,
    _SSL_ERROR_PHRASES,
    CONNECTION_ERROR_HINTS,
    RATE_LIMIT_HINTS,
    looks_like_bot_check,
    looks_like_drm_error,
    looks_like_live_offline,
)

ERROR_CATEGORIES: tuple[str, ...] = (
    "network",
    "http_platform",
    "filesystem",
    "tooling_media",
    "account_quota",
    "internal",
)

_STATUS_CODE_PATTERNS = {
    code: re.compile(rf"(?<!\d){code}(?!\d)")
    for code in ("401", "403", "404", "407", "410", "429", "451", "500", "502", "503", "504")
}
_SOCKET_ERROR_CODE_RE = re.compile(r"(?<!\d)(?:10054|10060|10061|11001)(?!\d)")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_EXIT_CODE_RE = re.compile(
    r"(?:exited with(?:\s+code)?|exit\s*code|return\s*code|returncode)\s*[:=]?\s*(-?\d+)",
    re.IGNORECASE,
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\r\n\"'<>|?*]+")

_DNS_PHRASES = (
    "getaddrinfo failed",
    "nameresolutionerror",
    "dnslookuperror",
    "temporary failure in name resolution",
    "could not resolve host",
    "name or service not known",
    "nodename nor servname provided",
    "11001",
)
_TIMEOUT_PHRASES = (
    "timed out",
    "readtimeout",
    "connecttimeout",
    "pooltimeout",
    "timeouterror",
    "socket.timeout",
    "10060",
)
_RESET_PHRASES = (
    "connection reset",
    "connectionreseterror",
    "connection aborted",
    "connectionabortederror",
    "remote end closed connection",
    "remotedisconnected",
    "broken pipe",
    "10054",
)
_OFFLINE_PHRASES = (
    "network is unreachable",
    "networkunreachable",
    "no internet",
    "internet offline",
    "device is offline",
    "you are offline",
    "appears to be offline",
    "connection refused",
    "connectionrefusederror",
    "failed to establish a new connection",
    "10061",
)
_GPU_ENCODER_PHRASES = (
    "h264_nvenc",
    "hevc_nvenc",
    "av1_nvenc",
    "h264_amf",
    "hevc_amf",
    "av1_amf",
    "h264_qsv",
    "hevc_qsv",
    "av1_qsv",
    "cannot load nvcuda.dll",
    "cannot load libnvidia-encode",
    "no nvenc capable devices",
    "nvenc api version",
    "unsupported gpu encoder",
    "gpu encoder unsupported",
    "hardware encoder unavailable",
    "qsv init failed",
    "amf failed",
)


@dataclass(frozen=True, slots=True)
class TechnicalDetails:
    """Structured technical metadata attached to an :class:`ErrorDiagnosis`."""

    engine: str = ""
    exit_code: int | None = None
    stderr_tail: str = ""
    url: str = ""
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize technical metadata to a plain JSON-safe dictionary."""
        return {
            "engine": self.engine,
            "exit_code": self.exit_code,
            "stderr_tail": self.stderr_tail,
            "url": self.url,
            "path": self.path,
        }

    def format_text(self) -> str:
        """Format non-empty technical metadata fields for technical log panes."""
        lines: list[str] = []
        if self.engine:
            lines.append(f"Engine: {self.engine}")
        if self.exit_code is not None:
            lines.append(f"Exit Code: {self.exit_code}")
        if self.url:
            lines.append(f"URL: {self.url}")
        if self.path:
            lines.append(f"Path: {self.path}")
        if self.stderr_tail:
            lines.append(f"Details:\n{self.stderr_tail}")
        return "\n".join(lines)


@dataclass(slots=True)
class ErrorDiagnosis:
    """Comprehensive diagnostic result for a runtime failure."""

    code: str
    category: str
    subcode: str
    title: str
    root_cause: str
    recovery_action: str
    severity: str  # 'CRITICAL' | 'WARNING' | 'INFO'
    sound_type: str  # 'MB_ICONHAND' | 'MB_ICONSTOP' | 'MB_ICONEXCLAMATION' | 'MB_ICONASTERISK'
    action_type: str | None = None
    can_fallback_cpu_x264: bool = False
    technical: TechnicalDetails = field(default_factory=TechnicalDetails)
    raw_log: str = ""

    @property
    def simple_message(self) -> str:
        """Backward-compatible alias for :attr:`root_cause`."""
        return self.root_cause

    @property
    def recommendation(self) -> str:
        """Backward-compatible alias for :attr:`recovery_action`."""
        return self.recovery_action

    def to_dict(self) -> dict[str, Any]:
        """Serialize the diagnosis into a plain dictionary."""
        return {
            "code": self.code,
            "category": self.category,
            "subcode": self.subcode,
            "title": self.title,
            "root_cause": self.root_cause,
            "recovery_action": self.recovery_action,
            "severity": self.severity,
            "sound_type": self.sound_type,
            "action_type": self.action_type,
            "can_fallback_cpu_x264": self.can_fallback_cpu_x264,
            "technical": self.technical.to_dict(),
            "raw_log": self.raw_log,
        }


def _tail_stderr(text: str, *, max_lines: int = 16, max_chars: int = 1200) -> str:
    cleaned = sanitize_log_text(str(text or "")).strip()
    if not cleaned:
        return ""
    lines = [ln.rstrip() for ln in cleaned.splitlines() if ln.strip()]
    tail = "\n".join(lines[-max_lines:]) if lines else cleaned
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


def _infer_engine(full_text_lower: str, explicit_engine: str) -> str:
    if explicit_engine:
        return str(explicit_engine).strip()
    for token, label in (
        ("yt-dlp", "yt-dlp"),
        ("yt_dlp", "yt-dlp"),
        ("youtube-dl", "yt-dlp"),
        ("gallery-dl", "gallery-dl"),
        ("gallery_dl", "gallery-dl"),
        ("ffprobe", "ffprobe"),
        ("ffmpeg", "ffmpeg"),
        ("magick.exe", "magick"),
        ("imagemagick", "magick"),
        ("curl_cffi", "curl_cffi"),
        ("httpx", "httpx"),
        ("supabase", "auth"),
        ("pkce", "auth"),
    ):
        if token in full_text_lower:
            return label
    return ""


def _infer_exit_code(error_input: Any, full_text: str, explicit_exit_code: int | None) -> int | None:
    if explicit_exit_code is not None and not isinstance(explicit_exit_code, bool):
        return int(explicit_exit_code)
    for attr in ("returncode", "exit_code"):
        val = getattr(error_input, attr, None)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    winerr = getattr(error_input, "winerror", None)
    if isinstance(winerr, int) and not isinstance(winerr, bool):
        return winerr
    errno_val = getattr(error_input, "errno", None)
    if isinstance(errno_val, int) and not isinstance(errno_val, bool):
        return errno_val
    m = _EXIT_CODE_RE.search(full_text)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return None


def _infer_url(full_text: str, explicit_url: str, context: str | None) -> str:
    candidate = str(explicit_url or "").strip()
    if not candidate and context and _URL_RE.match(context.strip()):
        candidate = context.strip()
    if not candidate:
        m = _URL_RE.search(full_text)
        if m:
            candidate = m.group(0)
    return sanitize_log_text(candidate).strip()


def _infer_path(full_text: str, explicit_path: str, context: str | None) -> str:
    candidate = str(explicit_path or "").strip()
    if not candidate and context and not _URL_RE.match(context.strip()):
        ctx = context.strip()
        if ":" in ctx or ctx.startswith(("/", "\\\\")):
            candidate = ctx
    if not candidate:
        m = _WIN_PATH_RE.search(full_text)
        if m:
            candidate = m.group(0)
    return sanitize_log_text(candidate).strip()


def _detect_gpu_subcode(text_lower: str) -> str:
    if "nvenc" in text_lower or "nvcuda" in text_lower or "nvidia" in text_lower:
        return "GPU_NVENC"
    if "_amf" in text_lower or "amf" in text_lower:
        return "GPU_AMF"
    if "_qsv" in text_lower or "qsv" in text_lower:
        return "GPU_QSV"
    return "GPU_ENCODER"


def _detect_tool_name(text_lower: str) -> str:
    for token, name in (
        ("magick.exe", "magick.exe"),
        ("imagemagick", "magick.exe"),
        ("gallery-dl", "gallery-dl"),
        ("gallery_dl", "gallery-dl"),
        ("yt-dlp", "yt-dlp"),
        ("yt_dlp", "yt-dlp"),
        ("ffprobe", "ffprobe"),
        ("ffmpeg", "ffmpeg"),
    ):
        if token in text_lower:
            return name
    return "media tool"


def diagnose_error(
    error_input: Any,
    *,
    context: str | None = None,
    engine: str = "",
    exit_code: int | None = None,
    stderr: str = "",
    url: str = "",
    path: str = "",
) -> ErrorDiagnosis:
    """Classify runtime exceptions or error strings into an :class:`ErrorDiagnosis`."""
    if isinstance(error_input, Exception):
        raw_log = f"{type(error_input).__name__}: {error_input!s}\n" + "".join(
            traceback.format_exception(type(error_input), error_input, error_input.__traceback__)
        )
        err_str = f"{type(error_input).__name__} {error_input!s}".strip()
    else:
        raw_log = str(error_input or "Unknown runtime error")
        err_str = str(error_input or "").strip()

    if stderr and stderr.strip() and stderr.strip() not in raw_log:
        raw_log = f"{raw_log}\n{stderr.strip()}".strip()

    raw_log = sanitize_log_text(raw_log)
    stderr_tail = _tail_stderr(stderr or raw_log)
    combined_for_meta = f"{err_str}\n{stderr}\n{context or ''}"

    err_lower = err_str.lower()
    stderr_lower = (stderr or "").lower()
    ctx_lower = (context or "").lower()

    # Strip raw URLs before matching numeric HTTP/socket codes so URLs like
    # https://example.com/404 or ?id=429 never trigger false positives.
    err_no_urls = _URL_RE.sub(" ", f"{err_lower} {stderr_lower}".strip())
    ctx_no_urls = _URL_RE.sub(" ", ctx_lower)
    full_text = f"{err_lower} {stderr_lower} {ctx_lower}".strip()
    full_text_no_urls = f"{err_no_urls} {ctx_no_urls}".strip()

    resolved_url = _infer_url(combined_for_meta, url, context)
    resolved_path = _infer_path(combined_for_meta, path, context)
    technical = TechnicalDetails(
        engine=_infer_engine(full_text, engine),
        exit_code=_infer_exit_code(error_input, combined_for_meta, exit_code),
        stderr_tail=stderr_tail,
        url=resolved_url,
        path=resolved_path,
    )

    def has_code(code: str) -> bool:
        return _STATUS_CODE_PATTERNS[code].search(err_no_urls) is not None

    def make(
        *,
        code: str,
        category: str,
        subcode: str,
        title: str,
        root_cause: str,
        recovery_action: str,
        severity: str,
        sound_type: str,
        action_type: str | None = None,
        can_fallback_cpu_x264: bool = False,
    ) -> ErrorDiagnosis:
        return ErrorDiagnosis(
            code=code,
            category=category,
            subcode=subcode,
            title=title,
            root_cause=root_cause,
            recovery_action=recovery_action,
            severity=severity,
            sound_type=sound_type,
            action_type=action_type,
            can_fallback_cpu_x264=can_fallback_cpu_x264,
            technical=technical,
            raw_log=raw_log,
        )

    # 1. ACCOUNT & QUOTAS
    if (
        "offline grace exceeded" in full_text_no_urls
        or "offline grace period" in full_text_no_urls
        or "offline_grace" in full_text_no_urls
    ):
        return make(
            code="ERR_OFFLINE_GRACE_EXCEEDED",
            category="account_quota",
            subcode="OFFLINE_GRACE_EXCEEDED",
            title="Offline Grace Period Exceeded",
            root_cause="Your cached session has exceeded the 7-day offline verification grace window.",
            recovery_action="Reconnect to the internet and sign in again via Account & Sessions to refresh your session.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if (
        "session expired" in full_text_no_urls
        or "refresh token expired" in full_text_no_urls
        or "invalid_grant" in full_text_no_urls
        or "jwt expired" in full_text_no_urls
        or "token has expired" in full_text_no_urls
    ):
        return make(
            code="ERR_SESSION_EXPIRED",
            category="account_quota",
            subcode="SESSION_EXPIRED",
            title="Account Session Expired",
            root_cause="Your account session token expired and could not be refreshed automatically.",
            recovery_action="Open Account & Sessions and sign in again to continue.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if (
        "quota_exhausted" in full_text_no_urls
        or "rolling 24h quota" in full_text_no_urls
        or "24h quota" in full_text_no_urls
        or "daily quota" in full_text_no_urls
        or "quota reached" in full_text_no_urls
        or "quota exhausted" in full_text_no_urls
    ):
        return make(
            code="ERR_QUOTA_EXHAUSTED",
            category="account_quota",
            subcode="ROLLING_24H_QUOTA",
            title="Rolling 24-Hour Quota Reached",
            root_cause="You have reached your rolling 24-hour allowance for this operation on your current plan.",
            recovery_action="Wait for your rolling 24-hour window to reset, or upgrade your plan in Account & Sessions.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            action_type="open_account",
        )

    # 2. FILESYSTEM: DISK FULL / PATH LENGTH / INVALID FILENAME / FILE LOCKED / PERMISSION DENIED
    if (
        "no space left on device" in full_text
        or "enospc" in full_text_no_urls
        or "errno 28" in full_text
        or "winerror 112" in full_text
        or "not enough space on the disk" in full_text
        or "disk full" in full_text
        or "insufficient disk space" in full_text
    ):
        return make(
            code="ERR_DISK_FULL",
            category="filesystem",
            subcode="ENOSPC",
            title="Disk Space Full",
            root_cause="Your target hard drive does not have enough free space to save this media file.",
            recovery_action="Delete unnecessary files to free up disk space, or click 'Change Save Folder' to select another drive.",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            action_type="change_dir",
        )

    raw_fs_path = str(path or "").strip()
    if (
        "winerror 206" in full_text_no_urls
        or "filename or extension is too long" in full_text_no_urls
        or "path too long" in full_text_no_urls
        or "exceeds 260" in full_text_no_urls
        or "max_path" in full_text_no_urls
        or (len(raw_fs_path) > 260 and ("filenotfounderror" in full_text_no_urls or "oserror" in full_text_no_urls))
    ):
        return make(
            code="ERR_PATH_TOO_LONG",
            category="filesystem",
            subcode="WINDOWS_MAX_PATH",
            title="Windows Path Exceeds 260 Characters",
            root_cause="The target file path exceeds Windows' 260-character MAX_PATH limit.",
            recovery_action="Click 'Change Save Folder' to pick a shorter folder path (e.g. D:\\Media) or shorten the filename template.",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            action_type="change_dir",
        )

    if (
        "winerror 123" in full_text_no_urls
        or "syntax of the filename, directory name, or volume label is incorrect" in full_text_no_urls
        or "invalid filename" in full_text_no_urls
        or "illegal character" in full_text_no_urls
        or "invalid path character" in full_text_no_urls
    ):
        return make(
            code="ERR_INVALID_FILENAME",
            category="filesystem",
            subcode="INVALID_CHARS",
            title="Invalid Filename Characters",
            root_cause="The output filename or directory contains characters forbidden by Windows (< > : \" / \\ | ? *).",
            recovery_action="Rename the target or choose a clean save folder without special reserved characters.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="change_dir",
        )

    if (
        "winerror 32" in full_text_no_urls
        or "being used by another process" in full_text_no_urls
        or "cannot access the file because it is being used" in full_text_no_urls
        or "sharing violation" in full_text_no_urls
    ):
        return make(
            code="ERR_FILE_LOCKED",
            category="filesystem",
            subcode="FILE_LOCKED",
            title="Target File In Use (Locked)",
            root_cause="Another program (such as a media player, Explorer preview, or antivirus) is currently locking the file.",
            recovery_action="Close any app using the output file, wait a moment, and click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if (
        "permissionerror" in full_text
        or "eacces" in full_text_no_urls
        or "errno 13" in full_text_no_urls
        or "winerror 5" in full_text
        or "access is denied" in full_text
    ):
        return make(
            code="ERR_PERMISSION_DENIED",
            category="filesystem",
            subcode="EACCES",
            title="Folder Access Denied (Permission Error)",
            root_cause="Windows denied permission to save files into the selected save directory.",
            recovery_action="Click 'Change Save Folder' and pick a directory in your user folder (e.g., Downloads or Videos).",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            action_type="change_dir",
        )

    # 3. NETWORK: SSL / PROXY / DNS / TIMEOUT / CONNECTION RESET / OFFLINE
    if any(kw in full_text_no_urls for kw in _SSL_ERROR_PHRASES):
        return make(
            code="ERR_SSL_ERROR",
            category="network",
            subcode="SSL_CERTIFICATE",
            title="SSL / TLS Certificate Error",
            root_cause="The secure HTTPS connection failed because the server's SSL/TLS certificate could not be verified.",
            recovery_action="Verify your PC date/time is accurate, check any proxy or antivirus HTTPS scanning, and click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if (
        "proxyerror" in full_text_no_urls
        or "proxy connection refused" in full_text_no_urls
        or "proxy authentication" in full_text_no_urls
        or has_code("407")
    ):
        is_proxy_auth = has_code("407") or "proxy authentication" in full_text_no_urls or "proxy auth" in full_text_no_urls
        return make(
            code="ERR_PROXY_FAILED",
            category="network",
            subcode="PROXY_AUTH_FAILED" if is_proxy_auth else "PROXY_CONNECTION_FAILED",
            title="Proxy Authentication Failed (407)" if is_proxy_auth else "Proxy Connection Failed",
            root_cause=(
                "The configured proxy rejected your username or password (HTTP 407)."
                if is_proxy_auth
                else "Could not connect to the proxy server configured in Advanced settings."
            ),
            recovery_action="Verify the proxy host, port, username, and password in Advanced settings, or clear the proxy field.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type=None,
        )

    if (
        any(kw in full_text_no_urls for kw in CONNECTION_ERROR_HINTS)
        or any(kw in full_text_no_urls for kw in _DNS_PHRASES)
        or any(kw in full_text_no_urls for kw in _TIMEOUT_PHRASES)
        or any(kw in full_text_no_urls for kw in _RESET_PHRASES)
        or any(kw in full_text_no_urls for kw in _OFFLINE_PHRASES)
        or "urlerror" in full_text_no_urls
        or "connecterror" in full_text_no_urls
        or _SOCKET_ERROR_CODE_RE.search(full_text_no_urls) is not None
    ):
        if any(kw in full_text_no_urls for kw in _DNS_PHRASES):
            subcode = "DNS_FAILED"
            title = "DNS Resolution Failed"
            root_cause="Your internet or network could not resolve the server's domain name (DNS lookup failed)."
            recovery_action="Check your internet connection or DNS settings (e.g. 1.1.1.1 / 8.8.8.8), then click 'Retry Download'."
        elif any(kw in full_text_no_urls for kw in _TIMEOUT_PHRASES):
            subcode = "TIMEOUT"
            title = "Network Connection Timed Out"
            root_cause="Your internet or network request timed out waiting for the remote server to respond."
            recovery_action="Verify the site is reachable, check for VPN/firewall throttling, and click 'Retry Download'."
        elif any(kw in full_text_no_urls for kw in _RESET_PHRASES):
            subcode = "CONNECTION_RESET"
            title = "Connection Reset by Server"
            root_cause="Your internet or network connection was forcibly closed or reset by the remote server."
            recovery_action="Wait a few seconds for the connection to stabilize, then click 'Retry Download' to resume."
        else:
            subcode = "OFFLINE"
            title = "Network Connection Lost / Offline"
            root_cause="Your internet or network connection is offline or unreachable while communicating with the server."
            recovery_action="Check your Wi-Fi or Ethernet connection, then click 'Retry Download' to resume."

        return make(
            code="ERR_NET_DISCONNECTED",
            category="network",
            subcode=subcode,
            title=title,
            root_cause=root_cause,
            recovery_action=recovery_action,
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type="retry",
        )

    # 4. HTTP & PLATFORM
    if "cloudflare anti-bot challenge" in full_text or (
        has_code("403") and ("impersonate" in full_text or "cloudflare" in full_text or "cf-ray" in full_text)
    ):
        return make(
            code="ERR_CLOUDFLARE_403",
            category="http_platform",
            subcode="CLOUDFLARE_403",
            title="Cloudflare Protection Blocked (403)",
            root_cause="The site's Cloudflare security system blocked automated requests with an anti-bot challenge.",
            recovery_action="Chrome TLS impersonation is active. Import browser cookies under 'Advanced > Browser cookies' or retry with a clean session.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if not has_code("429") and (
        (any(hint in full_text for hint in RATE_LIMIT_HINTS) and (has_code("403") or "api.github.com" in full_text or "github" in full_text))
        or (
            ctx_lower.strip() == "update check"
            and (has_code("403") or "forbidden" in err_no_urls or "http error 403" in err_no_urls)
        )
    ):
        return make(
            code="ERR_GITHUB_RATE_LIMIT",
            category="http_platform",
            subcode="GITHUB_RATE_LIMIT",
            title="Update Check Temporarily Blocked",
            root_cause="GitHub is temporarily limiting update checks from your network. This is not a problem with your PC or your settings.",
            recovery_action="Wait about an hour and click 'Check for Updates' again. To update right now, open the Releases page in your browser and download the latest installer manually.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if has_code("429") or any(hint in full_text_no_urls for hint in RATE_LIMIT_HINTS):
        return make(
            code="ERR_RATE_LIMITED_429",
            category="http_platform",
            subcode="RATE_LIMIT_429",
            title="Server Rate Limited (HTTP 429)",
            root_cause="The website is temporarily limiting downloads because too many requests were sent in a short time.",
            recovery_action="Wait 1 to 2 minutes for the site rate limit to cool down, then click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if any(kw in full_text_no_urls for kw in _AGE_RESTRICTED_PHRASES):
        return make(
            code="ERR_AGE_RESTRICTED",
            category="http_platform",
            subcode="AGE_RESTRICTED",
            title="18+ Age Verification Required",
            root_cause="This media is age-restricted and requires signed-in age verification before it can be downloaded.",
            recovery_action="Click 'Setup Verification / Auth' to import browser cookies from a verified account.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            action_type="auth_setup",
        )

    if any(kw in full_text_no_urls for kw in _PRIVATE_CONTENT_PHRASES) or "login required" in full_text_no_urls:
        return make(
            code="ERR_PRIVATE_VIDEO",
            category="http_platform",
            subcode="PRIVATE_OR_LOGIN_REQUIRED",
            title="Private or Login-Required Content",
            root_cause="This media is private, member-only, or requires an authenticated session/cookies.",
            recovery_action="Ensure your account has access on the site, then load authenticated cookies under 'Advanced > Browser cookies'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if any(kw in full_text_no_urls for kw in _BOT_CHECK_CORE_PHRASES):
        return make(
            code="ERR_BOT_CHECK",
            category="http_platform",
            subcode="BOT_CHECK",
            title="Platform Sign-In Verification",
            root_cause="The platform wants proof of a real browser session before serving this media.",
            recovery_action="Pick your browser under 'Browser cookies' in the Advanced panel, or store a session in 'Account & Sessions', then retry.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if has_code("403") or "forbidden" in err_no_urls or "http error 403" in err_no_urls:
        if "youtube" in full_text or "youtu.be" in full_text or "unable to download video data" in err_no_urls:
            return make(
                code="ERR_YOUTUBE_403",
                category="http_platform",
                subcode="YOUTUBE_403",
                title="YouTube Blocked the Download (403)",
                root_cause="YouTube refused this download due to anti-bot verification.",
                recovery_action=(
                    "1. Click 'Retry Download' — the app will retry with alternate YouTube clients.\n"
                    "2. Configure browser cookies under Advanced -> Browser cookies.\n"
                    "3. Update yt-dlp under Help -> Check for Updates & Dependencies."
                ),
                severity="WARNING",
                sound_type="MB_ICONEXCLAMATION",
                action_type="auth_setup",
            )
        return make(
            code="ERR_HTTP_FORBIDDEN",
            category="http_platform",
            subcode="HTTP_403",
            title="Access Denied by Server (403 Forbidden)",
            root_cause="The server refused this request (HTTP 403 Forbidden), usually because it blocks automated clients or requires cookies.",
            recovery_action="Load your browser cookies under 'Advanced > Browser cookies' and try again, or verify the URL in your browser.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if looks_like_bot_check(err_no_urls):
        return make(
            code="ERR_BOT_CHECK",
            category="http_platform",
            subcode="BOT_CHECK",
            title="Platform Sign-In Verification",
            root_cause="The platform wants proof of a real browser session before serving this media.",
            recovery_action="Pick your browser under 'Browser cookies' in the Advanced panel, or store a session in 'Account & Sessions', then retry.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if has_code("401") or "http error 401" in err_no_urls or "401 unauthorized" in err_no_urls or (
        "unauthorized" in err_no_urls and ("http" in err_no_urls or "auth" in err_no_urls or "login" in err_no_urls)
    ):
        return make(
            code="ERR_UNAUTHORIZED",
            category="http_platform",
            subcode="HTTP_401",
            title="Authentication Required (401)",
            root_cause="The server requires a signed-in account or valid session credentials before serving this media.",
            recovery_action="Sign in via 'Account & Sessions' or import browser cookies under 'Advanced > Browser cookies', then retry.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="auth_setup",
        )

    if any(phrase in full_text_no_urls for phrase in _GEO_BLOCK_PHRASES) or has_code("451"):
        return make(
            code="ERR_GEOBLOCKED",
            category="http_platform",
            subcode="GEO_RESTRICTED",
            title="Country / Regional Block",
            root_cause="The content is geo-restricted and unavailable in your current country or region.",
            recovery_action="Configure an allowed country proxy under 'Advanced > Proxy' or connect via an authorized VPN region.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type=None,
        )

    if looks_like_drm_error(err_no_urls):
        return make(
            code="ERR_DRM_PROTECTED",
            category="http_platform",
            subcode="DRM_PROTECTED",
            title="DRM-Protected Content (Unsupported)",
            root_cause="This media stream is encrypted with Digital Rights Management (DRM) and cannot be downloaded.",
            recovery_action="Only non-DRM streams are supported. Check whether an unencrypted source is available.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type=None,
        )

    if looks_like_live_offline(full_text_no_urls):
        return make(
            code="ERR_LIVE_OFFLINE",
            category="http_platform",
            subcode="LIVE_OFFLINE",
            title="Live Stream Offline or Upcoming",
            root_cause="This live broadcast has not started yet, is currently offline, or its recording is unavailable.",
            recovery_action="Wait until the live stream begins or finishes processing, then click 'Retry Download'.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            action_type="retry",
        )

    if has_code("410") or "http error 410" in err_no_urls or "410 gone" in err_no_urls:
        return make(
            code="ERR_VIDEO_GONE_410",
            category="http_platform",
            subcode="HTTP_410",
            title="Media Permanently Removed (410)",
            root_cause="The server reports that this link has permanently expired or been removed (HTTP 410 Gone).",
            recovery_action="Fetch a fresh link from the source page or verify that the content is still published.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type=None,
        )

    if (
        has_code("404")
        or "404 not found" in err_no_urls
        or "http error 404" in err_no_urls
        or "page not found" in err_no_urls
        or "video unavailable" in err_no_urls
        or "removed by the uploader" in err_no_urls
    ):
        return make(
            code="ERR_VIDEO_DELETED_404",
            category="http_platform",
            subcode="HTTP_404",
            title="Not Found or Deleted (404)",
            root_cause="The requested media or page could not be found (HTTP 404) because it was deleted, moved, or mistyped.",
            recovery_action="Verify that the link opens in your browser or search for an alternative source.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type=None,
        )

    # 5. TOOLING & MEDIA
    if "ffmpeg not found" in full_text or "ffprobe not found" in full_text or "ffmpeg/ffprobe binary missing" in full_text or "ffmpeg_location" in full_text:
        return make(
            code="ERR_FFMPEG_MISSING",
            category="tooling_media",
            subcode="MISSING_FFMPEG",
            title="FFmpeg / FFprobe Binary Missing",
            root_cause="The FFmpeg/FFprobe binary is missing or could not be executed for media merging and inspection.",
            recovery_action="Place ffmpeg.exe and ffprobe.exe in the application's 'ffmpeg' folder or on your system PATH, or click 'Browse FFmpeg'.",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            action_type="ffmpeg_browse",
        )

    if (
        ("outdated" in full_text_no_urls or "too old" in full_text_no_urls or "please update" in full_text_no_urls)
        and any(t in full_text_no_urls for t in ("ffmpeg", "ffprobe", "yt-dlp", "yt_dlp", "gallery-dl", "gallery_dl", "magick", "imagemagick"))
    ):
        tool_name = _detect_tool_name(full_text_no_urls)
        return make(
            code="ERR_TOOL_OUTDATED",
            category="tooling_media",
            subcode=f"OUTDATED_{tool_name.upper().replace('.', '_').replace('-', '_')}",
            title=f"Outdated Tooling ({tool_name})",
            root_cause=f"The installed {tool_name} binary/library is outdated and does not support this format or extractor.",
            recovery_action=f"Update {tool_name} via Help > Check for Updates & Dependencies, then retry.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="update_tools",
        )

    if (
        ("missing" in full_text_no_urls or "not found" in full_text_no_urls or "not installed" in full_text_no_urls)
        and any(t in full_text_no_urls for t in ("yt-dlp", "yt_dlp", "gallery-dl", "gallery_dl", "magick.exe", "imagemagick"))
    ):
        tool_name = _detect_tool_name(full_text_no_urls)
        return make(
            code="ERR_TOOL_MISSING",
            category="tooling_media",
            subcode=f"MISSING_{tool_name.upper().replace('.', '_').replace('-', '_')}",
            title=f"Missing Tool ({tool_name})",
            root_cause=f"Required media tool '{tool_name}' is not installed or could not be found.",
            recovery_action=f"Install or update {tool_name} via Help > Check for Updates & Dependencies, then retry.",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            action_type="update_tools",
        )

    if any(kw in full_text_no_urls for kw in _GPU_ENCODER_PHRASES) or (
        ("nvenc" in full_text_no_urls or "qsv" in full_text_no_urls or "_amf" in full_text_no_urls)
        and any(err_tok in full_text_no_urls for err_tok in ("failed", "unsupported", "not found", "error", "unavailable", "no capable"))
    ):
        gpu_sub = _detect_gpu_subcode(full_text_no_urls)
        return make(
            code="ERR_GPU_ENCODER_UNSUPPORTED",
            category="tooling_media",
            subcode=gpu_sub,
            title="GPU Hardware Encoder Unsupported",
            root_cause="The selected GPU hardware encoder (NVENC / AMF / QSV) is unsupported by your GPU driver or FFmpeg build.",
            recovery_action="Switch to CPU software encoding (libx264) for reliable universal compatibility, then retry.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="fallback_cpu_x264",
            can_fallback_cpu_x264=True,
        )

    if "requested format is not available" in full_text_no_urls or "no video/audio format matching" in full_text_no_urls:
        return make(
            code="ERR_FORMAT_UNAVAILABLE",
            category="tooling_media",
            subcode="FORMAT_UNAVAILABLE",
            title="Format / Resolution Unavailable",
            root_cause="The exact requested video resolution or audio codec is not offered for this specific video.",
            recovery_action="Change Quality to 'Best available' or use 'List Formats' under Advanced settings to choose a valid format ID.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            action_type="change_quality",
        )

    if any(kw in full_text_no_urls for kw in _COOKIE_DB_ERROR_PHRASES):
        return make(
            code="ERR_DPAPI_COOKIE_LOCK",
            category="tooling_media",
            subcode="COOKIE_DB_LOCKED",
            title="Browser Cookie Database Locked",
            root_cause="Chrome or your web browser is currently open and locking its cookie database file.",
            recovery_action="Close Chrome/Edge completely, or use 'Import and validate' with a Netscape cookies.txt file.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="close_browser",
        )

    if (
        "codec mismatch" in full_text_no_urls
        or "incompatible codec" in full_text_no_urls
        or "unsupported codec" in full_text_no_urls
        or "unsupported pixel format" in full_text_no_urls
    ):
        return make(
            code="ERR_CODEC_MISMATCH",
            category="tooling_media",
            subcode="CODEC_MISMATCH",
            title="Codec / Container Mismatch",
            root_cause="The selected video/audio codec is incompatible with the chosen output container or pixel format.",
            recovery_action="Set Video/Audio Codec to 'Auto' or choose a compatible container such as MP4 (H.264/AAC) or MKV.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if (
        "postprocessing:" in err_no_urls
        or "postprocessing:" in full_text_no_urls
        or "error opening input files" in full_text_no_urls
        or "invalid data found when processing input" in full_text_no_urls
        or ("muxing" in full_text_no_urls and "error" in full_text_no_urls)
        or "unknown encoder" in full_text_no_urls
        or "encoder not found" in full_text_no_urls
        or "muxer not found" in full_text_no_urls
        or "could not write header" in full_text_no_urls
        or "conversion failed" in full_text_no_urls
        or "moov atom not found" in full_text_no_urls
        or "unsupported audio output format" in full_text_no_urls
        or "unsupported video output format" in full_text_no_urls
        or "codec not currently supported in container" in full_text_no_urls
        or "ffmpeg exited with" in full_text_no_urls
        or "ffmpeg conversion failed" in full_text_no_urls
    ):
        is_codec = any(
            tok in full_text_no_urls
            for tok in ("encoder", "codec", "unsupported audio output format", "unsupported video output format")
        )
        return make(
            code="ERR_POSTPROCESS_FAILED",
            category="tooling_media",
            subcode="CODEC_MISMATCH" if is_codec else "POSTPROCESS_FAILED",
            title="Conversion / Merge Step Failed",
            root_cause="The media was fetched but FFmpeg could not process or merge it due to an incompatible codec, muxing error, or incomplete input.",
            recovery_action="Click 'Retry Download' once. If it fails again, switch output format or reset custom codec/bitrate fields to 'Auto'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if (
        "0-byte" in full_text_no_urls
        or "integrity check failed" in full_text_no_urls
        or "corrupt stream" in full_text_no_urls
        or "truncated" in full_text_no_urls
        or "premature end" in full_text_no_urls
    ):
        return make(
            code="ERR_CORRUPT_STREAM",
            category="tooling_media",
            subcode="CORRUPT_OR_TRUNCATED_STREAM",
            title="Media Stream Integrity Failed",
            root_cause="The downloaded output file is incomplete, 0 bytes, truncated, or failed media health inspection.",
            recovery_action="Click 'Retry Download' to re-fetch the stream segments cleanly from the server.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type="retry",
        )

    if "fragment download failed" in full_text_no_urls or "hls/dash segment" in full_text_no_urls:
        return make(
            code="ERR_FRAGMENT_FAILED",
            category="tooling_media",
            subcode="FRAGMENT_FAILED",
            title="Stream Fragment Download Drop",
            root_cause="One or more live stream fragments (HLS/DASH) timed out during download.",
            recovery_action="Click 'Retry Download'. Downloading will automatically resume from the last saved fragment.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if (
        any(has_code(code) for code in ("500", "502", "503", "504"))
        or "internal server error" in err_no_urls
        or "bad gateway" in err_no_urls
        or "service unavailable" in err_no_urls
        or "gateway timeout" in err_no_urls
    ):
        return make(
            code="ERR_SERVER_5XX",
            category="http_platform",
            subcode="HTTP_5XX",
            title="Remote Server Error (5xx)",
            root_cause="The remote server or CDN returned a temporary server error (500/502/503/504).",
            recovery_action="This is a temporary issue on the remote site. Wait a moment and click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    if (
        "unsupportederror" in err_no_urls
        or "unsupported url" in err_no_urls
        or "no suitable extractor" in err_no_urls
        or "is not a valid url" in err_no_urls
    ):
        return make(
            code="ERR_UNSUPPORTED_URL",
            category="http_platform",
            subcode="UNSUPPORTED_URL",
            title="Unsupported or Invalid URL",
            root_cause="This link format is not supported by any built-in extractor or is not a valid media URL.",
            recovery_action="Verify the full page URL in your browser, or update yt-dlp under Help > Check for Updates & Dependencies.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            action_type=None,
        )

    if (
        "extractorerror" in err_no_urls
        or "unable to extract" in err_no_urls
        or "jsondecodeerror" in err_no_urls
        or "incompleteread" in err_no_urls
        or "failed to parse json" in err_no_urls
        or "unable to download webpage" in err_no_urls
        or "unable to download api page" in err_no_urls
        or "please report this issue" in err_no_urls
    ):
        return make(
            code="ERR_EXTRACTOR_FAILED",
            category="tooling_media",
            subcode="EXTRACTOR_FAILED",
            title="Site Extractor or Response Parse Failed",
            root_cause="The site returned an incomplete response or changed its page structure so the extractor could not read it.",
            recovery_action="Click 'Retry Download' once. If it continues failing, update yt-dlp under Help > Check for Updates & Dependencies.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            action_type="retry",
        )

    # 6. UNHANDLED EXCEPTION (FALLBACK)
    return make(
        code="ERR_UNHANDLED_EXCEPTION",
        category="internal",
        subcode="UNHANDLED_EXCEPTION",
        title="Unexpected Application Error",
        root_cause="An unexpected internal error occurred during the operation.",
        recovery_action="A sanitized diagnostic log has been recorded. Click 'Copy Details' to share with support or try retrying.",
        severity="CRITICAL",
        sound_type="MB_ICONSTOP",
        action_type="retry",
    )


__all__ = [
    "ERROR_CATEGORIES",
    "ErrorDiagnosis",
    "TechnicalDetails",
    "diagnose_error",
]
