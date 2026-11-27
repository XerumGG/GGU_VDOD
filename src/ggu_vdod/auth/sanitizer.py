"""Comprehensive log output and header sanitizer for GGU_VDOD."""

import re

SENSITIVE_PATTERNS = [
    # Redact userinfo credentials in URLs (e.g., scheme://user:pass@host -> scheme://[REDACTED]@host)
    (r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/?#\"'<>]+)@", r"\1[REDACTED]@"),
    # Redact scheme-less credentials in JSON/dict "proxy" values (e.g., "proxy": "user:pass@host")
    (r"""(?i)(["']proxy["']\s*:\s*["'])([^\s/@"'<>]+)@""", r"\1[REDACTED]@"),
    # Redact query/form key=value pairs
    (
        r"(?i)\b(password|pass|secret|token|api_key|access_token|auth_token|refresh_token|encrypted_secret|cookies_file|sig|signature|key)=([^\s&]+)",
        r"\1=***REDACTED***",
    ),
    # Redact sensitive JSON/dict string keys (double- or single-quoted)
    (
        r"""(?i)(["'])(password|secret|token|access_token|auth_token|refresh_token|encrypted_secret|cookies_file|api_key)\1\s*:\s*(["'])(?:\\.|(?!\3).)+\3""",
        r"\1\2\1: \3***REDACTED***\3",
    ),
    (r"(?i)\bbearer\s+[a-zA-Z0-9_\-\.]{10,}", r"Bearer ***REDACTED***"),
    (r"(?i)\bcookie:\s*[^\r\n]+", r"Cookie: ***REDACTED***"),
    (r"(?i)\bauthorization:\s*[^\r\n]+", r"Authorization: ***REDACTED***"),
]

_COMPILED_SENSITIVE_PATTERNS = [
    (re.compile(pattern), replacement) for pattern, replacement in SENSITIVE_PATTERNS
]

_SENSITIVE_DICT_KEYS = frozenset({
    "password",
    "pass",
    "secret",
    "token",
    "api_key",
    "access_token",
    "auth_token",
    "refresh_token",
    "encrypted_secret",
    "cookies_file",
})


def sanitize_log_text(text: str) -> str:
    """Sanitize log text by masking sensitive credentials, tokens, URL userinfo, and cookie strings."""
    if not text:
        return ""
    sanitized = text
    for pattern, replacement in _COMPILED_SENSITIVE_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


def sanitize_headers(headers: dict) -> dict:
    """Return a copy of HTTP headers dictionary with sensitive headers redacted."""
    if not headers or not isinstance(headers, dict):
        return {}
    clean_headers = {}
    for k, v in headers.items():
        key_lower = str(k).lower()
        if key_lower in {"authorization", "cookie", "proxy-authorization", "x-auth-token", "x-api-key"}:
            clean_headers[k] = "***REDACTED***"
        else:
            clean_headers[k] = sanitize_log_text(str(v))
    return clean_headers


def sanitize_dict(data: dict) -> dict:
    """Return a copy of a dict with sensitive keys and URL credentials redacted."""
    if not data or not isinstance(data, dict):
        return {}
    clean = {}
    for k, v in data.items():
        key_lower = str(k).lower()
        if key_lower in _SENSITIVE_DICT_KEYS:
            clean[k] = "***REDACTED***" if v else v
        elif key_lower == "proxy":
            if isinstance(v, str) and v:
                sanitized_proxy = sanitize_log_text(v)
                if "@" in sanitized_proxy and "://" not in sanitized_proxy:
                    sanitized_proxy = re.sub(r"^[^\s/@]+@", "[REDACTED]@", sanitized_proxy)
                clean[k] = sanitized_proxy
            else:
                clean[k] = v
        elif isinstance(v, dict):
            clean[k] = sanitize_dict(v)
        elif isinstance(v, str):
            clean[k] = sanitize_log_text(v)
        else:
            clean[k] = v
    return clean
