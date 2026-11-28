"""Error classification, natural language translation, and batch recovery reporting for GGU_VDOD."""

from collections import Counter
from dataclasses import dataclass
import re
import traceback
from typing import Any, Dict, Iterable, List, Optional

from ..auth.sanitizer import sanitize_log_text
from .network import (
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


@dataclass
class ErrorDetails:
    """Structured error details with natural language explanations and actions."""

    code: str
    title: str
    simple_message: str
    recommendation: str
    severity: str  # 'CRITICAL', 'WARNING', 'INFO'
    sound_type: str  # 'MB_ICONHAND', 'MB_ICONSTOP', 'MB_ICONEXCLAMATION', 'MB_ICONASTERISK'
    raw_log: str
    action_type: Optional[str] = None  # 'retry', 'change_dir', 'auth_setup', 'ffmpeg_browse', 'close_browser', 'change_quality'


_STATUS_CODE_PATTERNS = {
    code: re.compile(rf"(?<!\d){code}(?!\d)")
    for code in ("401", "403", "404", "407", "410", "429", "451", "500", "502", "503", "504")
}
_SOCKET_ERROR_CODE_RE = re.compile(r"(?<!\d)(?:10054|10060|10061)(?!\d)")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)


def _localize_error_text(code: str, field: str, default: str) -> str:
    """Look up optional ``errors.<code>.<field>`` translation, falling back safely."""
    try:
        from .i18n import i18n

        key = f"errors.{code}.{field}"
        translated = i18n.translate(key, default=None)
        if translated != key:
            return translated
        if field == "simple_message":
            alt_key = f"errors.{code}.message"
            alt_translated = i18n.translate(alt_key, default=None)
            if alt_translated != alt_key:
                return alt_translated
    except Exception:
        pass
    return default


def _make_error(
    *,
    code: str,
    title: str,
    simple_message: str,
    recommendation: str,
    severity: str,
    sound_type: str,
    raw_log: str,
    action_type: Optional[str] = None,
) -> ErrorDetails:
    return ErrorDetails(
        code=code,
        title=_localize_error_text(code, "title", title),
        simple_message=_localize_error_text(code, "simple_message", simple_message),
        recommendation=_localize_error_text(code, "recommendation", recommendation),
        severity=severity,
        sound_type=sound_type,
        raw_log=raw_log,
        action_type=action_type,
    )


def classify_error(error_input: Any, context: Optional[str] = None) -> ErrorDetails:
    """Classify runtime exceptions or error strings into natural language ErrorDetails."""
    if isinstance(error_input, Exception):
        raw_log = f"{type(error_input).__name__}: {str(error_input)}\n" + "".join(
            traceback.format_exception(type(error_input), error_input, error_input.__traceback__)
        )
        err_str = f"{type(error_input).__name__} {str(error_input)}".strip()
    else:
        raw_log = str(error_input or "Unknown runtime error")
        err_str = str(error_input or "").strip()

    raw_log = sanitize_log_text(raw_log)
    err_lower = err_str.lower()
    ctx_lower = (context or "").lower()

    # Strip raw URLs before matching numeric HTTP/socket codes so URLs like
    # https://example.com/404 or ?id=429 in context or logs never trigger false positives.
    err_no_urls = _URL_RE.sub(" ", err_lower)
    ctx_no_urls = _URL_RE.sub(" ", ctx_lower)
    full_text = f"{err_lower} {ctx_lower}"
    full_text_no_urls = f"{err_no_urls} {ctx_no_urls}"

    def has_code(code: str) -> bool:
        return _STATUS_CODE_PATTERNS[code].search(err_no_urls) is not None

    # 1. DISK SPACE FULL
    if (
        "no space left on device" in full_text
        or "errno 28" in full_text
        or "winerror 112" in full_text
        or "not enough space on the disk" in full_text
        or "disk full" in full_text
        or "insufficient disk space" in full_text
    ):
        return _make_error(
            code="ERR_DISK_FULL",
            title="Disk Space Full",
            simple_message="Your target hard drive does not have enough free space to save this media file.",
            recommendation="Delete unnecessary files to free up disk space, or click 'Change Save Folder' to select another drive.",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            raw_log=raw_log,
            action_type="change_dir",
        )

    # 2. SSL / TLS CERTIFICATE ERRORS (check before generic URLError network drop)
    if any(kw in full_text_no_urls for kw in _SSL_ERROR_PHRASES):
        return _make_error(
            code="ERR_SSL_ERROR",
            title="SSL / TLS Certificate Error",
            simple_message="The secure HTTPS connection failed because the server's SSL/TLS certificate could not be verified.",
            recommendation="Verify your PC date/time is accurate, check any proxy or antivirus HTTPS scanning, and click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 3. NETWORK CONNECTION LOST
    if (
        any(kw in full_text_no_urls for kw in CONNECTION_ERROR_HINTS)
        or "urlerror" in full_text_no_urls
        or _SOCKET_ERROR_CODE_RE.search(full_text_no_urls) is not None
    ):
        return _make_error(
            code="ERR_NET_DISCONNECTED",
            title="Network Connection Lost",
            simple_message="Your internet or network connection was interrupted while communicating with the server.",
            recommendation="Check your Wi-Fi or Ethernet connection, then click 'Retry Download' to resume.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type="retry",
        )

    # 4. CLOUDFLARE ANTI-BOT CHALLENGE (HTTP 403)
    if "cloudflare anti-bot challenge" in full_text or (has_code("403") and "impersonate" in full_text):
        return _make_error(
            code="ERR_CLOUDFLARE_403",
            title="Cloudflare Protection Blocked",
            simple_message="The site's security system blocked automated requests with a Cloudflare anti-bot challenge.",
            recommendation="Chrome TLS impersonation is active. Try importing browser cookies under 'Advanced > Browser cookies' to pass verification.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 4b. GITHUB API RATE LIMIT / UPDATE CHECK 403 (non-429)
    if not has_code("429") and (
        (any(hint in full_text for hint in RATE_LIMIT_HINTS) and (has_code("403") or "api.github.com" in full_text or "github" in full_text))
        or (
            ctx_lower.strip() == "update check"
            and (has_code("403") or "forbidden" in err_no_urls or "http error 403" in err_no_urls)
        )
    ):
        return _make_error(
            code="ERR_GITHUB_RATE_LIMIT",
            title="Update Check Temporarily Blocked",
            simple_message="GitHub is temporarily limiting update checks from your network. This is not a problem with your PC or your settings.",
            recommendation="Wait about an hour and click 'Check for Updates' again. To update right now, open the Releases page in your browser and download the latest installer manually.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 5. HTTP 429 TOO MANY REQUESTS / RATE LIMITED
    if has_code("429") or any(hint in full_text_no_urls for hint in RATE_LIMIT_HINTS):
        return _make_error(
            code="ERR_RATE_LIMITED_429",
            title="Server Rate Limited (HTTP 429)",
            simple_message="The website is temporarily limiting downloads because too many requests were sent in a short time.",
            recommendation="Wait 1 to 2 minutes for the site rate limit to cool down, then click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 6. 18+ AGE RESTRICTED CONTENT
    if any(kw in full_text_no_urls for kw in _AGE_RESTRICTED_PHRASES):
        return _make_error(
            code="ERR_AGE_RESTRICTED",
            title="18+ Age Verification Required",
            simple_message="This video is age-restricted and requires age confirmation before it can be downloaded.",
            recommendation="Click 'Setup Verification / Auth' to import browser cookies or connect to Mailpit test inbox.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 7. PRIVATE OR MEMBER-ONLY CONTENT
    if any(kw in full_text_no_urls for kw in _PRIVATE_CONTENT_PHRASES):
        return _make_error(
            code="ERR_PRIVATE_VIDEO",
            title="Private or Member-Only Content",
            simple_message="This video is marked private or restricted to authorized channel members only.",
            recommendation="Ensure your account has access on the site, then load authenticated cookies under 'Advanced > Browser cookies'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 8. PLATFORM BOT-CHECK / SIGN-IN WALL (e.g. YouTube "confirm you're not a bot")
    if any(kw in full_text_no_urls for kw in _BOT_CHECK_CORE_PHRASES):
        return _make_error(
            code="ERR_BOT_CHECK",
            title="Platform Sign-In Verification",
            simple_message="The platform wants proof of a real browser session before serving this media. This happens regularly on YouTube and similar sites.",
            recommendation="Pick your browser under 'Browser cookies' in the Advanced panel, or store a session in the 'Account & Sessions' tab - then start the download again.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 8b. GENERIC HTTP 403 FORBIDDEN (fallback after specific 403 handlers)
    if has_code("403") or "forbidden" in err_no_urls or "http error 403" in err_no_urls:
        # Special handling for YouTube's common 403
        if "youtube" in full_text or "youtu.be" in full_text or "unable to download video data" in err_no_urls:
            return _make_error(
                code="ERR_YOUTUBE_403",
                title="YouTube Blocked the Download (403)",
                simple_message="YouTube refused this download. This is YouTube's bot-check, not your internet. It happens on most anonymous downloads right now.",
                recommendation="1. Click 'Retry Download' — the app will automatically retry with alternate YouTube clients (Android/iOS/TV).\n2. If it still fails: Advanced → Browser cookies → pick your browser (Chrome/Edge/Firefox) OR paste the YouTube link without &list=... part.\n3. Update yt-dlp: Help → Check for Updates & Dependencies → Update.",
                severity="WARNING",
                sound_type="MB_ICONEXCLAMATION",
                raw_log=raw_log,
                action_type="auth_setup",
            )
        return _make_error(
            code="ERR_HTTP_FORBIDDEN",
            title="Access Denied by Server (403)",
            simple_message="The server refused to serve this request, usually because it wants a signed-in session or blocks automated tools.",
            recommendation="Load your browser cookies under 'Advanced > Browser cookies' and try again. If the site still refuses, open the link in your browser to confirm it works there.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 8c. ADDITIONAL BOT-CHECK SIGNATURES (po token, sabr streaming, nsig)
    if looks_like_bot_check(err_no_urls):
        return _make_error(
            code="ERR_BOT_CHECK",
            title="Platform Sign-In Verification",
            simple_message="The platform wants proof of a real browser session before serving this media. This happens regularly on YouTube and similar sites.",
            recommendation="Pick your browser under 'Browser cookies' in the Advanced panel, or store a session in the 'Account & Sessions' tab - then start the download again.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 8c. HTTP 401 UNAUTHORIZED
    if has_code("401") or "http error 401" in err_no_urls or "401 unauthorized" in err_no_urls or (
        "unauthorized" in err_no_urls and ("http" in err_no_urls or "auth" in err_no_urls or "login" in err_no_urls)
    ):
        return _make_error(
            code="ERR_UNAUTHORIZED",
            title="Authentication Required (401)",
            simple_message="The server requires a signed-in account or valid session credentials before serving this media.",
            recommendation="Sign in via 'Account & Sessions' or import browser cookies under 'Advanced > Browser cookies', then retry.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="auth_setup",
        )

    # 9. REGIONAL OR GEOGRAPHIC BLOCK (must precede 404 so "Video unavailable ... in your country" is geo-blocked)
    if any(phrase in full_text_no_urls for phrase in _GEO_BLOCK_PHRASES) or has_code("451"):
        return _make_error(
            code="ERR_GEOBLOCKED",
            title="Country / Regional Block",
            simple_message="The video uploader has restricted viewing to specific countries or geographical regions.",
            recommendation="Configure an allowed country proxy under 'Advanced > Proxy' or use a VPN.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type=None,
        )

    # 10. DRM-PROTECTED CONTENT
    if looks_like_drm_error(err_no_urls):
        return _make_error(
            code="ERR_DRM_PROTECTED",
            title="DRM-Protected Content",
            simple_message="This media stream is protected by Digital Rights Management (DRM) encryption and cannot be downloaded.",
            recommendation="Only non-DRM streams can be saved. Check whether an unencrypted source is available.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type=None,
        )

    # 11. LIVE STREAM OFFLINE OR UPCOMING
    if looks_like_live_offline(full_text_no_urls):
        return _make_error(
            code="ERR_LIVE_OFFLINE",
            title="Live Stream Offline or Upcoming",
            simple_message="This live broadcast has not started yet, is currently offline, or its recording is unavailable.",
            recommendation="Wait until the live stream begins or finishes processing, then click 'Retry Download'.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            raw_log=raw_log,
            action_type="retry",
        )

    # 12. HTTP 410 GONE / EXPIRED URL
    if has_code("410") or "http error 410" in err_no_urls or "410 gone" in err_no_urls:
        return _make_error(
            code="ERR_VIDEO_GONE_410",
            title="Media Permanently Removed (410)",
            simple_message="The server reports that this link has permanently expired or been removed (HTTP 410 Gone).",
            recommendation="Fetch a fresh link from the source page or verify that the content is still published.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type=None,
        )

    # 13. VIDEO REMOVED OR DELETED (HTTP 404)
    if has_code("404") or "video unavailable" in err_no_urls or "removed by the uploader" in err_no_urls:
        return _make_error(
            code="ERR_VIDEO_DELETED_404",
            title="Video Removed or Deleted (404)",
            simple_message="The requested video link is no longer available because it was deleted or removed by the uploader.",
            recommendation="Verify that the link is correct in your browser or search for an alternative mirror upload.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type=None,
        )

    # 14. FFMPEG MISSING
    if "ffmpeg not found" in full_text or "ffmpeg/ffprobe binary missing" in full_text or "ffmpeg_location" in full_text:
        return _make_error(
            code="ERR_FFMPEG_MISSING",
            title="FFmpeg / FFprobe Binary Missing",
            simple_message="The FFmpeg encoder binary is missing or could not be loaded for media merging.",
            recommendation="Place ffmpeg.exe and ffprobe.exe in the application's 'ffmpeg' folder or on your system PATH, or click 'Browse FFmpeg'.",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            raw_log=raw_log,
            action_type="ffmpeg_browse",
        )

    # 15. FORMAT OR RESOLUTION UNAVAILABLE
    if "requested format is not available" in full_text_no_urls or "no video/audio format matching" in full_text_no_urls:
        return _make_error(
            code="ERR_FORMAT_UNAVAILABLE",
            title="Format / Resolution Unavailable",
            simple_message="The exact requested video resolution or audio codec is not offered for this specific video.",
            recommendation="Change Quality to 'Best available' or use 'List Formats' under Advanced settings to choose a valid format ID.",
            severity="INFO",
            sound_type="MB_ICONASTERISK",
            raw_log=raw_log,
            action_type="change_quality",
        )

    # 16. FILE IN USE / LOCKED BY ANOTHER PROCESS (must precede PERMISSION_DENIED)
    if (
        "winerror 32" in full_text_no_urls
        or "being used by another process" in full_text_no_urls
        or "cannot access the file because it is being used" in full_text_no_urls
        or "sharing violation" in full_text_no_urls
    ):
        return _make_error(
            code="ERR_FILE_LOCKED",
            title="Target File In Use (Locked)",
            simple_message="Another program (such as a media player, Explorer preview, or antivirus) is currently locking the file.",
            recommendation="Close any app using the output file, wait a moment, and click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 17. PERMISSION DENIED (WinError 5)
    if "permissionerror" in full_text or "winerror 5" in full_text or "access is denied" in full_text:
        return _make_error(
            code="ERR_PERMISSION_DENIED",
            title="Folder Access Denied (Permission Error)",
            simple_message="Windows denied permission to save files into the selected save directory.",
            recommendation="Click 'Change Save Folder' and pick a directory in your user folder (e.g., Downloads or Videos).",
            severity="CRITICAL",
            sound_type="MB_ICONSTOP",
            raw_log=raw_log,
            action_type="change_dir",
        )

    # 18. COOKIE DATABASE LOCKED (DPAPI)
    if any(kw in full_text_no_urls for kw in _COOKIE_DB_ERROR_PHRASES):
        return _make_error(
            code="ERR_DPAPI_COOKIE_LOCK",
            title="Browser Cookie Database Locked",
            simple_message="Chrome or your web browser is currently open and locking its cookie database file.",
            recommendation="Close Chrome/Edge completely, or use 'Import and validate' with a Netscape cookies.txt file.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="close_browser",
        )

    # 19. PROXY FAILED
    if "proxyerror" in full_text_no_urls or "proxy connection refused" in full_text_no_urls or has_code("407"):
        return _make_error(
            code="ERR_PROXY_FAILED",
            title="Proxy Connection Failed",
            simple_message="Could not connect to the proxy server configured in Advanced settings.",
            recommendation="Check that the proxy host, port, and credentials are correct, or clear the proxy field.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type=None,
        )

    # 20. FFMPEG POSTPROCESSING / CODEC / MUX FAILED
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
        return _make_error(
            code="ERR_POSTPROCESS_FAILED",
            title="Conversion / Merge Step Failed",
            simple_message="The media was fetched but FFmpeg could not process or merge it. The downloaded data was likely incomplete, corrupted, or the site served an error page instead of the real stream.",
            recommendation="Click 'Retry Download' once. If it fails the same way again, switch to a different output format or quality (some sites serve broken streams for certain formats), and make sure the custom codec/bitrate fields are 'Auto' if you enabled conversion.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 21. CORRUPTED STREAM OR FILE
    if "0-byte" in full_text_no_urls or "integrity check failed" in full_text_no_urls or "corrupt stream" in full_text_no_urls:
        return _make_error(
            code="ERR_CORRUPT_STREAM",
            title="Media Stream Integrity Failed",
            simple_message="The downloaded output file is incomplete, 0 bytes, or failed media health inspection.",
            recommendation="Click 'Retry Download' to re-fetch the stream segments from the server.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type="retry",
        )

    # 22. FRAGMENT FAILED (must precede ERR_SERVER_5XX when a fragment error embeds HTTP 503)
    if "fragment download failed" in full_text_no_urls or "hls/dash segment" in full_text_no_urls:
        return _make_error(
            code="ERR_FRAGMENT_FAILED",
            title="Stream Fragment Download Drop",
            simple_message="One or more live stream fragments (HLS/DASH) timed out during download.",
            recommendation="Click 'Retry Download'. Downloading will automatically resume from the last saved fragment.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 23. HTTP 5XX SERVER ERRORS
    if (
        any(has_code(code) for code in ("500", "502", "503", "504"))
        or "internal server error" in err_no_urls
        or "bad gateway" in err_no_urls
        or "service unavailable" in err_no_urls
        or "gateway timeout" in err_no_urls
    ):
        return _make_error(
            code="ERR_SERVER_5XX",
            title="Remote Server Error (5xx)",
            simple_message="The remote server or CDN returned a temporary server error (500/502/503/504).",
            recommendation="This is a temporary issue on the remote site. Wait a moment and click 'Retry Download'.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 24. UNSUPPORTED URL (must precede ERR_EXTRACTOR_FAILED)
    if (
        "unsupportederror" in err_no_urls
        or "unsupported url" in err_no_urls
        or "no suitable extractor" in err_no_urls
        or "is not a valid url" in err_no_urls
    ):
        return _make_error(
            code="ERR_UNSUPPORTED_URL",
            title="Unsupported or Invalid URL",
            simple_message="This link format is not supported by any built-in extractor or is not a valid media URL.",
            recommendation="Verify the full page URL in your browser, or update yt-dlp under Help > Check for Updates & Dependencies.",
            severity="WARNING",
            sound_type="MB_ICONHAND",
            raw_log=raw_log,
            action_type=None,
        )

    # 25. EXTRACTOR / RESPONSE PARSE FAILURE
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
        return _make_error(
            code="ERR_EXTRACTOR_FAILED",
            title="Site Extractor or Response Parse Failed",
            simple_message="The site returned an incomplete response or changed its page structure so the extractor could not read it.",
            recommendation="Click 'Retry Download' once. If it continues failing, update yt-dlp under Help > Check for Updates & Dependencies.",
            severity="WARNING",
            sound_type="MB_ICONEXCLAMATION",
            raw_log=raw_log,
            action_type="retry",
        )

    # 26. UNHANDLED EXCEPTION (FALLBACK)
    return _make_error(
        code="ERR_UNHANDLED_EXCEPTION",
        title="Unexpected Application Error",
        simple_message="An unexpected internal error occurred during the operation.",
        recommendation="A sanitized diagnostic log has been recorded. Click 'Copy Details' to share with support or try retrying.",
        severity="CRITICAL",
        sound_type="MB_ICONSTOP",
        raw_log=raw_log,
        action_type="retry",
    )


def _normalize_failure_item(entry: Any) -> Dict[str, Any]:
    """Convert any failure record (tuple, dict, DownloadJob, or str) into a recovery dict."""
    if isinstance(entry, dict):
        url = str(entry.get("url") or "")
        if entry.get("code") and ("title" in entry) and ("message" in entry or "simple_message" in entry):
            raw_source = entry.get("raw_log")
            if raw_source is None:
                raw_source = entry.get("error") or entry.get("message") or entry.get("simple_message") or ""
            return {
                "url": url,
                "code": str(entry["code"]),
                "title": str(entry["title"]),
                "message": str(entry.get("message") or entry.get("simple_message") or ""),
                "recommendation": str(entry.get("recommendation") or ""),
                "action_type": entry.get("action_type"),
                "raw_log": sanitize_log_text(str(raw_source)),
            }
        err_val = entry.get("error") or entry.get("error_message") or entry.get("message") or ""
        details = classify_error(err_val, context=url)
        return {
            "url": url,
            "code": details.code,
            "title": details.title,
            "message": details.simple_message,
            "recommendation": details.recommendation,
            "action_type": details.action_type,
            "raw_log": details.raw_log,
        }

    if isinstance(entry, (tuple, list)):
        url = str(entry[0] or "") if len(entry) >= 1 else ""
        err_val = entry[1] if len(entry) >= 2 else ""
        details = classify_error(err_val, context=url)
    elif hasattr(entry, "url") and hasattr(entry, "error"):
        url = str(getattr(entry, "url", "") or "")
        err_details = getattr(entry, "error_details", None)
        if isinstance(err_details, ErrorDetails):
            details = err_details
        else:
            details = classify_error(getattr(entry, "error", "") or "", context=url)
    else:
        url = ""
        details = classify_error(entry)

    return {
        "url": url,
        "code": details.code,
        "title": details.title,
        "message": details.simple_message,
        "recommendation": details.recommendation,
        "action_type": details.action_type,
        "raw_log": details.raw_log,
    }


def build_batch_recovery_report(failures: Iterable[Any]) -> Dict[str, Any]:
    """Aggregate queue failures into a structured recovery report grouped by error code."""
    items: List[Dict[str, Any]] = [_normalize_failure_item(item) for item in (failures or ())]
    counts = Counter(item["code"] for item in items)
    by_code = dict(counts.most_common())
    total_failed = len(items)
    if total_failed == 0:
        summary = "No failed items."
    else:
        breakdown = ", ".join(f"{code} ({count})" for code, count in by_code.items())
        summary = f"{total_failed} item(s) failed: {breakdown}"
    return {
        "total_failed": total_failed,
        "by_code": by_code,
        "items": items,
        "summary": summary,
    }


def format_batch_recovery_text(report: Dict[str, Any]) -> str:
    """Format a batch recovery report dict as sanitized, human-readable text."""
    total_failed = int(report.get("total_failed", 0) or 0)
    summary = str(report.get("summary") or f"{total_failed} item(s) failed.")
    by_code = report.get("by_code") or {}
    items = report.get("items") or []

    lines = [
        "=== GGU_VDOD Batch Recovery Report ===",
        f"Total Failed: {total_failed}",
        f"Summary: {summary}",
    ]
    if by_code:
        lines.append("Breakdown:")
        for code, count in by_code.items():
            lines.append(f"  - {code}: {count}")

    if items:
        lines.append("")
        lines.append("Failed Items:")
        for idx, item in enumerate(items, start=1):
            url_display = sanitize_log_text(str(item.get("url") or "(no URL)"))
            code = str(item.get("code") or "ERR_UNHANDLED_EXCEPTION")
            title = str(item.get("title") or "")
            message = str(item.get("message") or "")
            recommendation = str(item.get("recommendation") or "")
            action_type = item.get("action_type") or "none"
            lines.append(f"[{idx}] {url_display}")
            lines.append(f"    Code:        {code} ({title})")
            lines.append(f"    Reason:      {message}")
            lines.append(f"    Next Action: {recommendation} [action={action_type}]")
    return "\n".join(lines)
