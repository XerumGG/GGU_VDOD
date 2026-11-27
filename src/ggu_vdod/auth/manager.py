"""High-level Authentication Manager service for domain resolution and session TTL enforcement."""

import fnmatch
import ipaddress
from urllib.parse import urlparse

from .store import (
    clear_all_sessions, forget_domain_session, get_domain_session,
    purge_expired_sessions as store_purge_expired_sessions, save_domain_session,
)


def extract_domain(url_or_domain: str) -> str:
    """Extract clean domain or IP address from URL, host:port, or user:pass@host string."""
    if not url_or_domain:
        return ""
    text = url_or_domain.strip().lower()
    if not text:
        return ""
    if "://" in text:
        try:
            return urlparse(text).hostname or ""
        except ValueError:
            return ""
    # Handle bare unbracketed IPv6 addresses such as "::1" or "2001:db8::1".
    if text.count(":") > 1 and "[" not in text and "@" not in text and "/" not in text:
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            pass
    try:
        return urlparse(f"//{text}").hostname or ""
    except ValueError:
        return ""


class AuthManager:
    """Authentication lifecycle manager for GGU_VDOD."""

    @staticmethod
    def extract_domain(url_or_domain: str) -> str:
        return extract_domain(url_or_domain)

    @classmethod
    def authenticate_domain(
        cls,
        domain_or_url: str,
        account_label: str,
        secret: str = "",
        auth_mode: str = "credentials",
        expires_in_days: int = 30,
    ) -> dict:
        """Register or update an authenticated domain session."""
        domain = extract_domain(domain_or_url)
        if not domain:
            raise ValueError("Invalid domain name or URL.")
        return save_domain_session(domain, account_label, secret, auth_mode, expires_in_days)

    @classmethod
    def resolve_domain_session(cls, domain_or_url: str) -> dict | None:
        """Fetch active session for domain (with parent-domain fallback) if valid and not expired."""
        domain = extract_domain(domain_or_url)
        if not domain:
            return None
        session = get_domain_session(domain)
        if session is not None:
            return None if session.get("is_expired") else session

        try:
            ipaddress.ip_address(domain)
            return None
        except ValueError:
            pass

        parts = domain.split(".")
        # Walk parent domains down to registrable two-label domains (avoid bare TLDs).
        for idx in range(1, len(parts) - 1):
            parent_domain = ".".join(parts[idx:])
            parent_session = get_domain_session(parent_domain)
            if parent_session is not None and not parent_session.get("is_expired"):
                return parent_session
        return None

    @classmethod
    def is_domain_authorized(cls, domain_or_url: str) -> bool:
        """Check if an unexpired session exists for domain."""
        session = cls.resolve_domain_session(domain_or_url)
        return session is not None

    @classmethod
    def forget_session(cls, domain_or_url: str) -> bool:
        """Forget session for specified domain or URL."""
        domain = extract_domain(domain_or_url)
        return forget_domain_session(domain)

    @classmethod
    def clear_all(cls) -> int:
        """Clear all active stored sessions."""
        return clear_all_sessions()

    @classmethod
    def purge_expired_sessions(cls) -> int:
        """Purge all expired domain sessions in a single store write."""
        return store_purge_expired_sessions()

    @classmethod
    def validate_allowlist(cls, domain_or_url: str, allowlist: list[str]) -> bool:
        """Check if domain matches any pattern in domain allowlist."""
        domain = extract_domain(domain_or_url)
        if not domain or not allowlist:
            return False
        for pattern in allowlist:
            p = pattern.strip().lower()
            if fnmatch.fnmatch(domain, p) or domain == p:
                return True
        return False
