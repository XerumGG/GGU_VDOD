"""High-level Authentication Manager service for domain resolution and session TTL enforcement."""

import fnmatch
import ipaddress
from urllib.parse import urlparse

from .store import (
    clear_all_sessions, forget_domain_session, get_domain_session,
    purge_expired_sessions as store_purge_expired_sessions, save_domain_session,
)

# Public second-level domains that must never be matched as a parent domain.
_TWO_LABEL_SLDS = frozenset({
    "co.uk", "org.uk", "net.uk", "gov.uk", "ac.uk", "me.uk", "ltd.uk", "plc.uk", "sch.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "asn.au", "id.au",
    "co.jp", "or.jp", "ne.jp", "ac.jp", "ad.jp", "ed.jp", "go.jp", "gr.jp",
    "com.br", "net.br", "org.br", "gov.br", "edu.br",
    "co.in", "net.in", "org.in", "gov.in", "ac.in", "edu.in", "res.in",
    "co.nz", "net.nz", "org.nz", "govt.nz", "ac.nz",
    "co.za", "org.za", "gov.za", "ac.za", "net.za",
    "co.kr", "or.kr", "ne.kr", "go.kr", "ac.kr",
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn",
    "com.tw", "org.tw", "net.tw", "gov.tw", "edu.tw",
    "com.hk", "org.hk", "net.hk", "gov.hk", "edu.hk",
    "com.sg", "org.sg", "net.sg", "gov.sg", "edu.sg",
    "com.mx", "org.mx", "gob.mx", "edu.mx",
    "com.ar", "org.ar", "gov.ar", "edu.ar",
    "com.tr", "org.tr", "gov.tr", "edu.tr",
    "co.id", "or.id", "go.id", "ac.id",
    "co.il", "org.il", "gov.il", "ac.il",
    "co.th", "or.th", "go.th", "ac.th",
    "com.my", "org.my", "gov.my", "edu.my",
    "com.ph", "org.ph", "gov.ph", "edu.ph",
    "com.vn", "org.vn", "gov.vn", "edu.vn",
    "com.pl", "org.pl", "net.pl", "gov.pl", "edu.pl",
    "co.ke", "or.ke", "go.ke", "ac.ke",
    "com.ng", "org.ng", "gov.ng", "edu.ng",
    "com.eg", "org.eg", "gov.eg", "edu.eg",
    "com.sa", "org.sa", "gov.sa", "edu.sa",
    "com.ua", "org.ua", "gov.ua", "edu.ua",
    "com.ru", "org.ru", "net.ru",
    "com.es", "org.es", "gob.es", "edu.es",
    "co.at", "or.at", "gv.at", "ac.at",
})


def domain_lookup_candidates(domain: str) -> list[str]:
    """Return exact domain followed by valid registrable parent domains (skipping public suffixes)."""
    clean = (domain or "").strip().lower().rstrip(".")
    if not clean:
        return []
    try:
        ipaddress.ip_address(clean)
        return [clean]
    except ValueError:
        pass

    parts = clean.split(".")
    candidates = [clean]
    for idx in range(1, len(parts) - 1):
        parent = ".".join(parts[idx:])
        if parent in _TWO_LABEL_SLDS:
            continue
        candidates.append(parent)
    return candidates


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
        for candidate in domain_lookup_candidates(domain):
            session = get_domain_session(candidate)
            if session is not None:
                if candidate == domain and session.get("is_expired"):
                    return None
                if not session.get("is_expired"):
                    return session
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
