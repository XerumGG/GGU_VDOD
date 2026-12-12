"""RFC 8252 desktop OAuth PKCE (S256) + 127.0.0.1:0 loopback callback server.

Headless module: never imports PySide6 and never uses an embedded WebView.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer

_SUPPORTED_PROVIDERS = frozenset({"google", "github", "discord"})

_SUCCESS_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AMEBA Studio</title>
<style>
  :root { color-scheme: light dark; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    background: #111318; color: #f1f5f9;
  }
  @media (prefers-color-scheme: light) {
    body { background: #f8fafc; color: #0f172a; }
    .card { background: #ffffff !important; border-color: #cbd5e1 !important; }
    .sub { color: #475569 !important; }
  }
  .card {
    max-width: 420px; padding: 28px 32px; border-radius: 14px;
    border: 1px solid #2b3240; background: #181b22; text-align: center;
  }
  h1 { margin: 0 0 10px; font-size: 18px; font-weight: 600; }
  .sub { margin: 0; font-size: 14px; color: #94a3b8; line-height: 1.5; }
</style>
</head>
<body>
  <div class="card">
    <h1>Signed in to AMEBA Studio &mdash; you can close this tab.</h1>
    <p class="sub">Authentication completed. Return to the AMEBA Studio desktop window.</p>
  </div>
</body>
</html>
"""

_ERROR_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AMEBA Studio Sign-In</title>
<style>
  :root { color-scheme: light dark; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    background: #111318; color: #f1f5f9;
  }
  @media (prefers-color-scheme: light) {
    body { background: #f8fafc; color: #0f172a; }
    .card { background: #ffffff !important; border-color: #cbd5e1 !important; }
  }
  .card {
    max-width: 420px; padding: 28px 32px; border-radius: 14px;
    border: 1px solid #2b3240; background: #181b22; text-align: center;
  }
  h1 { margin: 0 0 10px; font-size: 18px; font-weight: 600; }
  p { margin: 0; font-size: 14px; opacity: 0.8; line-height: 1.5; }
</style>
</head>
<body>
  <div class="card">
    <h1>Sign-in could not be completed</h1>
    <p>Return to AMEBA Studio to try again or sign in with Email 6-digit code.</p>
  </div>
</body>
</html>
"""


class PKCEError(Exception):
    """Base error raised when PKCE OAuth flow fails, times out, or is cancelled."""


class PKCECancelledError(PKCEError):
    """Raised when the user cancels browser OAuth sign-in."""


class PKCETimeoutError(PKCEError):
    """Raised when the browser OAuth callback does not arrive before timeout."""


class PKCEStateMismatchError(PKCEError):
    """Raised when the callback anti-CSRF state does not match the expected state."""


@dataclass(frozen=True, slots=True)
class PKCEChallenge:
    """Generated PKCE verifier, S256 challenge, and anti-CSRF state token."""

    code_verifier: str
    code_challenge: str
    state: str


def generate_pkce_challenge() -> PKCEChallenge:
    """Generate a fresh RFC 7636 S256 verifier/challenge pair and anti-CSRF state."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(32)
    return PKCEChallenge(
        code_verifier=code_verifier,
        code_challenge=code_challenge,
        state=state,
    )


def build_authorize_url(
    supabase_url: str,
    provider: str,
    port: int,
    code_challenge: str,
    state: str = "",
) -> str:
    """Build the Supabase GoTrue PKCE OAuth authorization URL."""
    clean_provider = str(provider or "").strip().lower()
    if clean_provider not in _SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported OAuth provider: {provider!r}")
    base = str(supabase_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("Supabase URL is required")

    redirect_to = f"http://127.0.0.1:{int(port)}/callback"
    params = {
        "provider": clean_provider,
        "redirect_to": redirect_to,
        "code_challenge": code_challenge,
        "code_challenge_method": "s256",
    }
    if state:
        params["state"] = state
    return f"{base}/auth/v1/authorize?{urllib.parse.urlencode(params)}"


class _LoopbackHTTPServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self, expected_state: str, done_event: threading.Event):
        self.expected_state = expected_state
        self.done_event = done_event
        self.auth_code: str | None = None
        self.error: PKCEError | None = None
        super().__init__(("127.0.0.1", 0), _CallbackHandler)


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _LoopbackHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if parsed.path != "/callback":
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not found")
            return

        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        received_state = (params.get("state") or [None])[0]
        if received_state is not None and self.server.expected_state:
            if not hmac.compare_digest(str(received_state), str(self.server.expected_state)):
                self.server.error = PKCEStateMismatchError(
                    "OAuth callback state mismatch. Try again or sign in with Email 6-digit code."
                )
                self._write_html(400, _ERROR_HTML_TEMPLATE)
                self.server.done_event.set()
                return

        oauth_error = (params.get("error") or [None])[0]
        if oauth_error:
            desc = (params.get("error_description") or [oauth_error])[0]
            self.server.error = PKCEError(
                f"Sign-in was declined ({desc}). Try again or sign in with Email 6-digit code."
            )
            self._write_html(400, _ERROR_HTML_TEMPLATE)
            self.server.done_event.set()
            return

        code = (params.get("code") or [None])[0]
        if not code or not str(code).strip():
            self.server.error = PKCEError(
                "Missing authorization code in callback. Try again or sign in with Email 6-digit code."
            )
            self._write_html(400, _ERROR_HTML_TEMPLATE)
            self.server.done_event.set()
            return

        self.server.auth_code = str(code).strip()
        self._write_html(200, _SUCCESS_HTML)
        self.server.done_event.set()

    def _write_html(self, status: int, body: str) -> None:
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)
        self.wfile.flush()


class LoopbackAuthServer:
    """Managed ``127.0.0.1:0`` loopback server capturing a single OAuth callback."""

    def __init__(self, expected_state: str = "") -> None:
        self._done_event = threading.Event()
        self._server = _LoopbackHTTPServer(expected_state, self._done_event)
        self._thread: threading.Thread | None = None
        self._closed = False

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}/callback"

    def start(self) -> int:
        if self._thread is not None:
            return self.port
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="ameba-pkce-loopback",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def wait_for_code(
        self,
        *,
        timeout: float = 120.0,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Block until the callback delivers an auth code, *cancel_event* fires, or *timeout* expires."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        try:
            while not self._done_event.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    raise PKCECancelledError("Browser sign-in was cancelled.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PKCETimeoutError(
                        "Browser sign-in timed out. Try again or sign in with Email 6-digit code."
                    )
                self._done_event.wait(timeout=min(0.05, remaining))

            if self._server.error is not None:
                raise self._server.error
            if not self._server.auth_code:
                raise PKCEError(
                    "No authorization code received. Try again or sign in with Email 6-digit code."
                )
            return self._server.auth_code
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._done_event.set()
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)


def run_pkce_oauth_flow(
    supabase_url: str,
    provider: str,
    *,
    timeout: float = 120.0,
    cancel_event: threading.Event | None = None,
    open_browser_fn: Callable[[str], bool] | None = None,
) -> tuple[str, str]:
    """Run the full system-browser PKCE loopback flow and return ``(auth_code, code_verifier)``."""
    challenge = generate_pkce_challenge()
    server = LoopbackAuthServer(expected_state=challenge.state)
    port = server.start()
    try:
        auth_url = build_authorize_url(
            supabase_url=supabase_url,
            provider=provider,
            port=port,
            code_challenge=challenge.code_challenge,
            state=challenge.state,
        )
        opener = open_browser_fn or webbrowser.open
        opener(auth_url)
        code = server.wait_for_code(timeout=timeout, cancel_event=cancel_event)
        return code, challenge.code_verifier
    finally:
        server.close()


__all__ = [
    "LoopbackAuthServer",
    "PKCECancelledError",
    "PKCEChallenge",
    "PKCEError",
    "PKCEStateMismatchError",
    "PKCETimeoutError",
    "build_authorize_url",
    "generate_pkce_challenge",
    "run_pkce_oauth_flow",
]
