"""Audio notification sound manager with distinct Windows error cues."""

import logging
import threading

logger = logging.getLogger(__name__)

try:
    import winsound
    HAS_WINSOUND = True
except ImportError:
    HAS_WINSOUND = False
except Exception as exc:
    logger.warning("Failed to initialize winsound audio backend: %s", exc)
    HAS_WINSOUND = False

_SOUND_LOCK = threading.Lock()

# MessageBeep is kept as a fallback.  Windows treats MB_ICONSTOP and
# MB_ICONHAND as aliases, and a user's sound scheme can map every system event
# to the same audio file.  The short Beep patterns below make categories
# recognisable even in that case.
SOUND_MAPPING = {
    "MB_ICONHAND": getattr(winsound, "MB_ICONHAND", 0x00000010) if HAS_WINSOUND else 0,
    "MB_ICONSTOP": getattr(winsound, "MB_ICONSTOP", 0x00000010) if HAS_WINSOUND else 0,
    "MB_ICONEXCLAMATION": getattr(winsound, "MB_ICONEXCLAMATION", 0x00000030) if HAS_WINSOUND else 0,
    "MB_ICONASTERISK": getattr(winsound, "MB_ICONASTERISK", 0x00000040) if HAS_WINSOUND else 0,
    "MB_OK": getattr(winsound, "MB_OK", 0x00000000) if HAS_WINSOUND else 0,
}

_DEFAULT_SOUND_PATTERNS = {
    "MB_ICONSTOP": ((392, 115), (330, 165)),
    "MB_ICONHAND": ((523, 100), (440, 100)),
    "MB_ICONEXCLAMATION": ((740, 105),),
    "MB_ICONASTERISK": ((988, 80),),
}

_ERROR_SOUND_PATTERNS = {
    "ERR_DISK_FULL": ((330, 120), (294, 170)),
    "ERR_NET_DISCONNECTED": ((523, 80), (392, 100)),
    "ERR_SSL_ERROR": ((622, 80), (466, 115)),
    "ERR_CLOUDFLARE_403": ((784, 75), (659, 100)),
    "ERR_GITHUB_RATE_LIMIT": ((659, 65), (587, 65), (494, 100)),
    "ERR_RATE_LIMITED_429": ((698, 70), (698, 70), (523, 110)),
    "ERR_AGE_RESTRICTED": ((988, 70), (1175, 90)),
    "ERR_PRIVATE_VIDEO": ((784, 100), (622, 125)),
    "ERR_BOT_CHECK": ((880, 65), (740, 65), (659, 95)),
    "ERR_YOUTUBE_403": ((740, 80), (587, 110)),
    "ERR_HTTP_FORBIDDEN": ((740, 95), (554, 125)),
    "ERR_UNAUTHORIZED": ((831, 70), (698, 70), (587, 105)),
    "ERR_VIDEO_DELETED_404": ((466, 95), (349, 130)),
    "ERR_VIDEO_GONE_410": ((440, 95), (311, 135)),
    "ERR_GEOBLOCKED": ((659, 95), (554, 120)),
    "ERR_DRM_PROTECTED": ((494, 90), (370, 135)),
    "ERR_LIVE_OFFLINE": ((880, 70), (988, 95)),
    "ERR_FFMPEG_MISSING": ((294, 130), (247, 185)),
    "ERR_FORMAT_UNAVAILABLE": ((1047, 75), (880, 100)),
    "ERR_FILE_LOCKED": ((415, 85), (415, 115)),
    "ERR_PERMISSION_DENIED": ((370, 115), (311, 165)),
    "ERR_DPAPI_COOKIE_LOCK": ((831, 80), (698, 110)),
    "ERR_PROXY_FAILED": ((587, 85), (440, 120)),
    "ERR_POSTPROCESS_FAILED": ((494, 80), (392, 80), (330, 120)),
    "ERR_CORRUPT_STREAM": ((554, 80), (415, 125)),
    "ERR_FRAGMENT_FAILED": ((740, 70), (622, 75), (494, 105)),
    "ERR_SERVER_5XX": ((659, 75), (523, 75), (440, 110)),
    "ERR_UNSUPPORTED_URL": ((587, 90), (494, 120)),
    "ERR_EXTRACTOR_FAILED": ((698, 80), (554, 115)),
    "ERR_UNHANDLED_EXCEPTION": ((262, 125), (220, 175)),
}


def _are_audio_alerts_enabled(enabled: bool | None) -> bool:
    """Resolve whether audio alerts are enabled from explicit arg or settings."""
    if enabled is not None:
        return bool(enabled)
    try:
        from ..config.manager import settings_manager

        return bool(settings_manager.get("audio_alerts", True))
    except Exception as exc:
        logger.warning("Failed to read audio_alerts setting; defaulting to True: %s", exc)
        return True


def sound_pattern_for(sound_type: str = "MB_ICONEXCLAMATION", error_code: str | None = None):
    """Return the audible pattern used for one classified error category."""
    if error_code is None and isinstance(sound_type, str) and sound_type.startswith("ERR_"):
        error_code = sound_type
        sound_type = "MB_ICONEXCLAMATION"
    return _ERROR_SOUND_PATTERNS.get(
        error_code or "",
        _DEFAULT_SOUND_PATTERNS.get(sound_type, _DEFAULT_SOUND_PATTERNS["MB_ICONEXCLAMATION"]),
    )


def _play_pattern_async(pattern, fallback_sound_type=None):
    """Play a beep pattern on a serialized worker thread; winsound.Beep blocks."""
    if not HAS_WINSOUND:
        return

    def _worker():
        with _SOUND_LOCK:
            try:
                for frequency, duration in pattern:
                    winsound.Beep(frequency, duration)
            except Exception as exc:
                logger.warning("winsound.Beep failed (%s); falling back to MessageBeep", exc)
                if fallback_sound_type is not None:
                    try:
                        winsound.MessageBeep(fallback_sound_type)
                    except Exception as fb_exc:
                        logger.warning("winsound.MessageBeep fallback failed: %s", fb_exc)

    threading.Thread(target=_worker, daemon=True).start()


def play_error_sound(
    error_code_or_sound: str = "MB_ICONEXCLAMATION",
    error_code: str | bool | None = None,
    enabled: bool | None = None,
    *,
    sound_type: str | None = None,
) -> None:
    """Play a recognisable sound pattern for a classified error when audio alerts are enabled.

    Supports both ``play_error_sound(error_code, enabled=...)`` and the legacy
    ``play_error_sound(sound_type, error_code, enabled=...)`` call signature.
    """
    resolved_enabled = enabled
    resolved_sound = sound_type or "MB_ICONEXCLAMATION"
    resolved_code: str | None = None

    if isinstance(error_code, bool):
        if resolved_enabled is None:
            resolved_enabled = error_code
        if error_code_or_sound in SOUND_MAPPING or error_code_or_sound in _DEFAULT_SOUND_PATTERNS:
            if sound_type is None:
                resolved_sound = error_code_or_sound
        else:
            resolved_code = error_code_or_sound
    else:
        if error_code_or_sound in SOUND_MAPPING or error_code_or_sound in _DEFAULT_SOUND_PATTERNS:
            if sound_type is None:
                resolved_sound = error_code_or_sound
            resolved_code = error_code
        else:
            resolved_code = error_code if error_code is not None else error_code_or_sound

    if not _are_audio_alerts_enabled(resolved_enabled):
        return

    _play_pattern_async(
        sound_pattern_for(resolved_sound, resolved_code),
        SOUND_MAPPING.get(
            resolved_sound,
            getattr(winsound, "MB_ICONEXCLAMATION", 0) if HAS_WINSOUND else 0,
        ),
    )


def play_success_sound(enabled: bool | None = None) -> None:
    """Play Windows asterisk/notification chime on successful operation completion."""
    if not _are_audio_alerts_enabled(enabled):
        return
    _play_pattern_async(
        ((988, 80),),
        getattr(winsound, "MB_ICONASTERISK", 0) if HAS_WINSOUND else 0,
    )
