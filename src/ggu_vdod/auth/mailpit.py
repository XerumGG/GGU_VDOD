"""Mailpit REST API client, local staging domain allowlist validator, and built-in embedded test mail server with Web UI for GGU_VDOD."""

from email import policy as email_policy
from email.parser import BytesParser
import fnmatch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import re
import socketserver
import threading
import time
import urllib.parse
import urllib.request
import uuid

logger = logging.getLogger(__name__)

DEFAULT_MAILPIT_URL = "http://127.0.0.1:8025"
DEFAULT_TEST_DOMAIN_ALLOWLIST = ["localhost", "127.0.0.1", "*.local", "*.test", "*.staging", "*.dev"]
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Regex matcher for verification/confirmation links inside captured emails
VERIFICATION_LINK_REGEX = re.compile(
    r"https?://[^\s\"'<>]+\b(?:verify|confirm|activate|register|token|login|auth|session)[^\s\"'<>]*",
    re.IGNORECASE,
)

MAILPIT_HTML_WEB_UI = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Mailpit - Local Test Inbox (GGU_VDOD)</title>
    <style>
        body { background-color: #0d0d0d; color: #e2e2e2; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 24px; }
        .header { display: flex; align-items: center; justify-content: space-between; border-bottom: 1px solid #2a2a2a; padding-bottom: 16px; margin-bottom: 20px; }
        .title { font-size: 20px; font-weight: 700; color: #ffffff; display: flex; align-items: center; gap: 10px; }
        .badge { background: #e5484d; color: #fff; padding: 4px 10px; border-radius: 12px; font-size: 12px; font-weight: 600; }
        .status { color: #57c26a; font-weight: 600; font-size: 14px; }
        table { width: 100%; border-collapse: collapse; margin-top: 10px; background: #141414; border-radius: 8px; overflow: hidden; border: 1px solid #282828; }
        th, td { text-align: left; padding: 12px 16px; border-bottom: 1px solid #222222; }
        th { background: #1a1a1a; color: #888888; font-size: 12px; text-transform: uppercase; letter-spacing: 0.5px; }
        tr:hover { background: #1f1f1f; }
        .verify-btn { background: #e5484d; color: white; text-decoration: none; padding: 6px 14px; border-radius: 4px; font-weight: 600; font-size: 12px; display: inline-block; }
        .verify-btn:hover { background: #c53f43; }
        .btn-clear { background: #222; color: #ff6b6b; border: 1px solid #444; padding: 8px 16px; border-radius: 6px; cursor: pointer; font-weight: 600; }
        .btn-clear:hover { background: #333; }
        .empty-msg { text-align: center; padding: 40px; color: #666666; font-style: italic; }
    </style>
</head>
<body>
    <div class="header">
        <div class="title">Mailpit Web Inbox <span class="badge">GGU_VDOD Local Staging</span></div>
        <div style="display:flex; gap:12px; align-items:center;">
            <span class="status">__STATUS_TEXT__</span>
            <button class="btn-clear" onclick="clearMailbox()">Clear Mailbox</button>
        </div>
    </div>
    <p style="color: #888; font-size: 13px;">Capturing local test emails & account verification tokens for staging sites (localhost, 127.0.0.1, *.local, *.test).</p>
    <div id="mailbox-container">Loading captured messages...</div>

    <script>
        async function loadMessages() {
            try {
                const res = await fetch('/api/v1/messages');
                const data = await res.json();
                const container = document.getElementById('mailbox-container');
                if (!data.messages || data.messages.length === 0) {
                    container.innerHTML = '<table><tr><th>From</th><th>To</th><th>Subject</th><th>Action / Verification</th></tr><tr><td colspan="4" class="empty-msg">No captured messages in mailbox. Send a local test verification email to see it here.</td></tr></table>';
                    return;
                }
                let html = '<table><tr><th>From</th><th>To</th><th>Subject</th><th>Date</th><th>Action / Verification</th></tr>';
                const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
                for (const msg of data.messages) {
                    const detailRes = await fetch('/api/v1/message/' + encodeURIComponent(msg.ID));
                    const detail = await detailRes.json();
                    const body = (detail.Text || detail.HTML || '');
                    const linkMatch = body.match(/https?:\\/\\/[^\\s"'<>]+\\b(?:verify|confirm|activate|register|token|login|auth|session)[^\\s"'<>]*/i);
                    let actionHtml = '-';
                    if (linkMatch) {
                        const safeLink = esc(linkMatch[0]);
                        actionHtml = `<a class="verify-btn" href="${safeLink}" target="_blank" rel="noopener noreferrer">Verify Session</a>`;
                    }
                    html += `<tr><td>${esc(msg.From.Address)}</td><td>${esc(msg.To[0].Address)}</td><td><strong>${esc(msg.Subject)}</strong></td><td>${esc(msg.Created)}</td><td>${actionHtml}</td></tr>`;
                }
                html += '</table>';
                container.innerHTML = html;
            } catch (err) {
                document.getElementById('mailbox-container').innerHTML = '<div style="color:red; padding:20px;">Error connecting to local Mailpit server.</div>';
            }
        }
        async function clearMailbox() {
            if (confirm("Clear all captured messages?")) {
                await fetch('/api/v1/messages', { method: 'DELETE' });
                loadMessages();
            }
        }
        loadMessages();
        setInterval(loadMessages, 3000);
    </script>
</body>
</html>
"""


def is_staging_domain(domain: str, allowlist: list[str] = None) -> bool:
    """Check if domain is explicitly allowed for local Mailpit test automation."""
    if not domain:
        return False
    clean_domain = domain.strip().lower()
    patterns = allowlist or DEFAULT_TEST_DOMAIN_ALLOWLIST

    for pattern in patterns:
        p = pattern.strip().lower()
        if fnmatch.fnmatch(clean_domain, p) or clean_domain == p:
            return True
    return False


def _extract_address(value, default: str = "") -> str:
    """Normalize string or {'Address'/'Email': ...} into a plain email string."""
    if isinstance(value, dict):
        return str(value.get("Address") or value.get("Email") or value.get("address") or default)
    if isinstance(value, str):
        return value
    return default


def _extract_recipients(value, default: str = "user@local") -> list[str]:
    """Normalize To field (string, dict, or list) into a list of email strings."""
    if isinstance(value, list):
        items = [_extract_address(v) for v in value]
        items = [item for item in items if item]
        return items or [default]
    addr = _extract_address(value)
    return [addr] if addr else [default]


def _make_message_record(
    from_addr: str = "test@local",
    to_addrs: str | list[str] = "user@local",
    subject: str = "Local Test Verification",
    text: str = "",
    html: str = "",
    msg_id: str | None = None,
) -> dict:
    """Build a normalized internal message record for _EmbeddedMailpitHandler."""
    recipients = _extract_recipients(to_addrs)
    snippet_source = (text or re.sub(r"<[^>]+>", " ", html or "")).strip()
    return {
        "ID": msg_id or str(uuid.uuid4())[:8],
        "From": _extract_address(from_addr, "test@local"),
        "To": recipients,
        "Subject": subject or "(No Subject)",
        "Created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "Text": text or "",
        "HTML": html or (f"<p>{text}</p>" if text else ""),
        "Snippet": snippet_source[:80],
    }


def _format_summary(msg: dict) -> dict:
    """Serialize a stored message into Mailpit's summary JSON shape."""
    to_list = _extract_recipients(msg.get("To"), "user@local")
    return {
        "ID": msg["ID"],
        "From": {"Address": _extract_address(msg.get("From"), "test@local")},
        "To": [{"Address": addr} for addr in to_list],
        "Subject": msg.get("Subject", "Local Test Verification"),
        "Created": msg.get("Created", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        "Snippet": msg.get("Snippet", ""),
    }


def _format_detail(msg: dict) -> dict:
    """Serialize a stored message into Mailpit's full detail JSON shape."""
    summary = _format_summary(msg)
    summary["Text"] = msg.get("Text", "") or ""
    summary["HTML"] = msg.get("HTML", "") or ""
    return summary


class _ThreadingMailpitHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _EmbeddedSMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _EmbeddedSMTPHandler(socketserver.StreamRequestHandler):
    """Minimal local RFC-5321 SMTP listener that feeds captured emails into _EmbeddedMailpitHandler."""

    def handle(self):
        self.wfile.write(b"220 127.0.0.1 GGU_VDOD Embedded Mailpit ESMTP\r\n")
        self.wfile.flush()

        mail_from = ""
        rcpt_to: list[str] = []

        while True:
            raw_line = self.rfile.readline(65536)
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            upper = line.upper()

            if upper.startswith("EHLO"):
                self.wfile.write(b"250-127.0.0.1\r\n250 OK\r\n")
            elif upper.startswith("HELO"):
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith("MAIL FROM:"):
                mail_from = line[10:].strip().strip("<>").split()[0] if line[10:].strip() else ""
                rcpt_to = []
                self.wfile.write(b"250 OK\r\n")
            elif upper.startswith("RCPT TO:"):
                addr = line[8:].strip().strip("<>").split()[0] if line[8:].strip() else ""
                if addr:
                    rcpt_to.append(addr)
                self.wfile.write(b"250 OK\r\n")
            elif upper == "DATA":
                self.wfile.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                self.wfile.flush()
                data_chunks: list[bytes] = []
                while True:
                    chunk = self.rfile.readline(65536)
                    if not chunk:
                        break
                    if chunk in (b".\r\n", b".\n", b"."):
                        break
                    if chunk.startswith(b".."):
                        chunk = chunk[1:]
                    data_chunks.append(chunk)
                self._store_raw_email(b"".join(data_chunks), mail_from, rcpt_to)
                mail_from = ""
                rcpt_to = []
                self.wfile.write(b"250 OK\r\n")
            elif upper == "RSET":
                mail_from = ""
                rcpt_to = []
                self.wfile.write(b"250 OK\r\n")
            elif upper == "NOOP":
                self.wfile.write(b"250 OK\r\n")
            elif upper == "QUIT":
                self.wfile.write(b"221 Bye\r\n")
                self.wfile.flush()
                break
            else:
                self.wfile.write(b"500 Command not recognized\r\n")
            self.wfile.flush()

    @staticmethod
    def _store_raw_email(raw_bytes: bytes, envelope_from: str, envelope_to: list[str]) -> None:
        parsed = BytesParser(policy=email_policy.default).parsebytes(raw_bytes)
        from_hdr = str(parsed.get("From") or envelope_from or "test@local")
        to_hdr = parsed.get_all("To", [])
        to_list = [str(v) for v in to_hdr] if to_hdr else (envelope_to or ["user@local"])
        subject = str(parsed.get("Subject") or "(No Subject)")

        text_parts: list[str] = []
        html_parts: list[str] = []
        if parsed.is_multipart():
            for part in parsed.walk():
                if part.is_multipart():
                    continue
                ctype = part.get_content_type()
                try:
                    content = part.get_content()
                except Exception as exc:
                    logger.debug("Email multipart decode fallback: %s", exc)
                    payload = part.get_payload(decode=True) or b""
                    content = payload.decode("utf-8", errors="replace")
                if not isinstance(content, str):
                    continue
                if ctype == "text/html":
                    html_parts.append(content)
                elif ctype == "text/plain":
                    text_parts.append(content)
        else:
            ctype = parsed.get_content_type()
            try:
                content = parsed.get_content()
            except Exception as exc:
                logger.debug("Email single-part decode fallback: %s", exc)
                payload = parsed.get_payload(decode=True) or b""
                content = payload.decode("utf-8", errors="replace")
            if isinstance(content, str):
                if ctype == "text/html":
                    html_parts.append(content)
                else:
                    text_parts.append(content)

        record = _make_message_record(
            from_addr=from_hdr,
            to_addrs=to_list,
            subject=subject,
            text="\n".join(text_parts),
            html="\n".join(html_parts),
        )
        with _EmbeddedMailpitHandler._messages_lock:
            _EmbeddedMailpitHandler.captured_messages.append(record)


class _EmbeddedMailpitHandler(BaseHTTPRequestHandler):
    """HTTP handler serving Mailpit REST API (/api/v1/...) and Web UI Dashboard (/ index.html)."""

    captured_messages: list[dict] = []
    _messages_lock = threading.RLock()

    def log_message(self, format, *args):
        pass  # Silent server logging

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            http_port = EmbeddedMailpitServer.http_port or self.server.server_address[1]
            smtp_port = EmbeddedMailpitServer.smtp_port
            status_text = f"Local Capture Running (127.0.0.1:{http_port}"
            if smtp_port:
                status_text += f", SMTP :{smtp_port}"
            status_text += ")"
            html = MAILPIT_HTML_WEB_UI.replace("__STATUS_TEXT__", status_text)
            self.wfile.write(html.encode("utf-8"))
        elif path == "/api/v1/info":
            with self._messages_lock:
                msg_count = len(self.captured_messages)
            self._send_json(200, {
                "v": "v1.2.0-embedded",
                "messages": msg_count,
                "unread": msg_count,
                "tags": ["GGU_VDOD"],
                "http_port": EmbeddedMailpitServer.http_port or self.server.server_address[1],
                "smtp_port": EmbeddedMailpitServer.smtp_port,
            })
        elif path == "/api/v1/messages":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                limit = max(1, int(query.get("limit", ["50"])[0]))
            except (TypeError, ValueError):
                limit = 50
            with self._messages_lock:
                total = len(self.captured_messages)
                recent = list(reversed(self.captured_messages))[:limit]
            msg_list = [_format_summary(msg) for msg in recent]
            self._send_json(200, {"messages": msg_list, "total": total})
        elif path.startswith("/api/v1/message/"):
            raw_id = path[len("/api/v1/message/"):]
            msg_id = urllib.parse.unquote(raw_id)
            with self._messages_lock:
                found = next((m for m in self.captured_messages if m["ID"] == msg_id), None)
            if found:
                self._send_json(200, _format_detail(found))
            else:
                self._send_json(404, {"error": "Message not found"})
        else:
            self._send_json(404, {"error": "Not Found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/v1/send":
            self._send_json(404, {"error": "Not Found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Invalid Content-Length"})
            return

        if length < 0 or length > 10 * 1024 * 1024:
            self._send_json(400, {"error": "Payload size out of bounds"})
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "Invalid JSON payload"})
            return

        if not isinstance(payload, dict):
            self._send_json(400, {"error": "JSON object expected"})
            return

        from_val = payload.get("From") if "From" in payload else payload.get("from", "test@local")
        to_val = payload.get("To") if "To" in payload else payload.get("to", "user@local")
        subject = payload.get("Subject") if "Subject" in payload else payload.get("subject", "Local Test Verification")
        text = payload.get("Text") if "Text" in payload else payload.get("text", "")
        html = payload.get("HTML") if "HTML" in payload else payload.get("html", "")
        custom_id = payload.get("ID") if "ID" in payload else payload.get("id")

        record = _make_message_record(
            from_addr=from_val,
            to_addrs=to_val,
            subject=str(subject or "(No Subject)"),
            text=str(text or ""),
            html=str(html or ""),
            msg_id=str(custom_id) if custom_id else None,
        )
        with self._messages_lock:
            self.captured_messages.append(record)
        self._send_json(200, {"ID": record["ID"], "status": "ok"})

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/v1/messages":
            with self._messages_lock:
                self.captured_messages.clear()
            self._send_json(200, {"status": "ok"})
        elif path.startswith("/api/v1/message/"):
            raw_id = path[len("/api/v1/message/"):]
            msg_id = urllib.parse.unquote(raw_id)
            with self._messages_lock:
                self.captured_messages[:] = [m for m in self.captured_messages if m["ID"] != msg_id]
            self._send_json(200, {"status": "ok"})
        else:
            self._send_json(404, {"error": "Not Found"})

    def _send_json(self, status_code, data):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        http_port = EmbeddedMailpitServer.http_port or self.server.server_address[1]
        self.send_header("Access-Control-Allow-Origin", f"http://127.0.0.1:{http_port}")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode("utf-8"))


class EmbeddedMailpitServer:
    """Built-in local test mail server (HTTP REST/Web UI + local SMTP) if external Mailpit is missing."""

    _server_thread = None
    _httpd = None
    _smtp_thread = None
    _smtpd = None
    _lifecycle_lock = threading.RLock()
    http_port: int | None = None
    smtp_port: int | None = None

    @classmethod
    def start_if_needed(cls, port: int = 8025, smtp_port: int = 1025) -> bool:
        with cls._lifecycle_lock:
            if cls._httpd is not None:
                if cls._smtpd is None:
                    cls._start_smtp_listener(smtp_port)
                return True
            try:
                cls._httpd = _ThreadingMailpitHTTPServer(("127.0.0.1", port), _EmbeddedMailpitHandler)
                cls.http_port = cls._httpd.server_address[1]
                cls._server_thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
                cls._server_thread.start()
                cls._start_smtp_listener(smtp_port)
                return True
            except Exception as exc:
                logger.warning("Failed to start embedded Mailpit server on port %s: %s", port, exc)
                cls.stop()
                return False

    @classmethod
    def _start_smtp_listener(cls, smtp_port: int = 1025) -> bool:
        """Start lightweight local SMTP listener, falling back to an ephemeral port if needed."""
        for candidate_port in (smtp_port, 0) if smtp_port != 0 else (0,):
            try:
                cls._smtpd = _EmbeddedSMTPServer(("127.0.0.1", candidate_port), _EmbeddedSMTPHandler)
                cls.smtp_port = cls._smtpd.server_address[1]
                cls._smtp_thread = threading.Thread(target=cls._smtpd.serve_forever, daemon=True)
                cls._smtp_thread.start()
                return True
            except OSError as exc:
                logger.debug("Embedded SMTP listener bind failed on port %s: %s", candidate_port, exc)
                cls._smtpd = None
                cls.smtp_port = None
        return False

    @classmethod
    def stop(cls) -> None:
        """Shut down embedded HTTP and SMTP servers cleanly."""
        with cls._lifecycle_lock:
            if cls._httpd is not None:
                try:
                    cls._httpd.shutdown()
                    cls._httpd.server_close()
                except Exception as exc:
                    logger.warning("Error shutting down embedded Mailpit HTTP server: %s", exc)
                cls._httpd = None
                cls._server_thread = None
                cls.http_port = None
            if cls._smtpd is not None:
                try:
                    cls._smtpd.shutdown()
                    cls._smtpd.server_close()
                except Exception as exc:
                    logger.warning("Error shutting down embedded Mailpit SMTP server: %s", exc)
                cls._smtpd = None
                cls._smtp_thread = None
                cls.smtp_port = None

    @classmethod
    def add_sample_test_message(
        cls,
        subject="Local Staging Account Verification",
        from_addr="auth@staging.local",
        to_addr="test@local",
        body="Welcome! Click https://staging.local/verify?token=ggu_test_token_123 to activate your session.",
    ) -> dict:
        msg = _make_message_record(
            from_addr=from_addr,
            to_addrs=to_addr,
            subject=subject,
            text=body,
            html=f"<p>{body}</p>",
        )
        with _EmbeddedMailpitHandler._messages_lock:
            _EmbeddedMailpitHandler.captured_messages.append(msg)
        return msg


class MailpitClient:
    """HTTP REST API client for local Mailpit capture server."""

    def __init__(self, base_url: str = DEFAULT_MAILPIT_URL):
        self.base_url = (base_url or "").rstrip("/")
        self.smtp_port: int | None = None
        self.last_info: dict = {}

    @staticmethod
    def _is_localhost_url(url: str) -> tuple[bool, int | None]:
        try:
            parsed = urllib.parse.urlparse(url)
            host = (parsed.hostname or "").lower()
            return host in _LOCAL_HOSTS, parsed.port
        except ValueError:
            return False, None

    def is_server_running(self) -> bool:
        """Check if Mailpit is running; only auto-start embedded fallback for default local URLs."""
        is_local, port = self._is_localhost_url(self.base_url)

        if self.base_url and not is_local:
            # Custom non-localhost URL: probe ONLY that URL and never start local 8025.
            candidates = (self.base_url,)
            allow_embedded_fallback = False
        elif is_local and port not in (None, 8025):
            # Custom local port (e.g. test server on ephemeral port): probe only that URL.
            candidates = (self.base_url,)
            allow_embedded_fallback = False
        else:
            candidates = (self.base_url, "http://127.0.0.1:8025", "http://localhost:8025")
            allow_embedded_fallback = True

        for candidate in candidates:
            if not candidate:
                continue
            try:
                url = candidate.rstrip("/")
                req = urllib.request.Request(f"{url}/api/v1/info", headers={"User-Agent": "GGU_VDOD/0.1"})
                with urllib.request.urlopen(req, timeout=1.2) as resp:
                    if resp.status == 200:
                        info = json.loads(resp.read().decode("utf-8"))
                        self.base_url = url
                        if isinstance(info, dict):
                            self.last_info = info
                            self.smtp_port = info.get("smtp_port")
                        return True
            except Exception as exc:
                logger.debug("Mailpit server probe failed for %s: %s", candidate, exc)
                continue

        if allow_embedded_fallback and EmbeddedMailpitServer.start_if_needed(8025):
            self.base_url = f"http://127.0.0.1:{EmbeddedMailpitServer.http_port or 8025}"
            self.smtp_port = EmbeddedMailpitServer.smtp_port
            return True

        return False

    def list_messages(self, limit: int = 50) -> list[dict]:
        """Fetch summary of captured messages from Mailpit."""
        try:
            req = urllib.request.Request(
                f"{self.base_url}/api/v1/messages?limit={int(limit)}",
                headers={"User-Agent": "GGU_VDOD/0.1"},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data.get("messages", [])
        except Exception as exc:
            logger.warning("Mailpit list_messages failed for %s: %s", self.base_url, exc)
        return []

    def get_message(self, message_id: str) -> dict | None:
        """Fetch detailed content for a captured message."""
        try:
            encoded_id = urllib.parse.quote(str(message_id), safe="")
            req = urllib.request.Request(
                f"{self.base_url}/api/v1/message/{encoded_id}",
                headers={"User-Agent": "GGU_VDOD/0.1"},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("Mailpit get_message(%s) failed: %s", message_id, exc)
        return None

    @staticmethod
    def extract_links_from_message(msg: dict | None) -> list[str]:
        """Extract verification/confirmation URLs from an already-fetched message dict."""
        if not msg:
            return []
        text_content = msg.get("Text", "") or ""
        html_content = msg.get("HTML", "") or ""
        combined = f"{text_content}\n{html_content}"
        matches = VERIFICATION_LINK_REGEX.findall(combined)
        return list(dict.fromkeys(matches))

    def extract_verification_links(self, message_id: str) -> list[str]:
        """Extract verification/confirmation URLs from a captured email."""
        msg = self.get_message(message_id)
        return self.extract_links_from_message(msg)

    def send_message(
        self,
        from_addr: str,
        to_addr: str | list[str],
        subject: str,
        text: str = "",
        html: str = "",
    ) -> dict | None:
        """Send a test email via Mailpit HTTP POST /api/v1/send."""
        try:
            payload = json.dumps({
                "From": from_addr,
                "To": to_addr,
                "Subject": subject,
                "Text": text,
                "HTML": html,
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{self.base_url}/api/v1/send",
                data=payload,
                method="POST",
                headers={
                    "User-Agent": "GGU_VDOD/0.1",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status in (200, 201):
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("Mailpit send_message failed for %s: %s", self.base_url, exc)
        return None

    def delete_message(self, message_id: str) -> bool:
        """Delete a message from Mailpit inbox."""
        try:
            encoded_id = urllib.parse.quote(str(message_id), safe="")
            req = urllib.request.Request(
                f"{self.base_url}/api/v1/message/{encoded_id}",
                method="DELETE",
                headers={"User-Agent": "GGU_VDOD/0.1"},
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status in (200, 204)
        except Exception as exc:
            logger.warning("Mailpit delete_message(%s) failed: %s", message_id, exc)
            return False

    def delete_all_messages(self) -> bool:
        """Clear all messages from Mailpit inbox."""
        try:
            req = urllib.request.Request(f"{self.base_url}/api/v1/messages", method="DELETE", headers={"User-Agent": "GGU_VDOD/0.1"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status in (200, 204)
        except Exception as exc:
            logger.warning("Mailpit delete_all_messages failed: %s", exc)
            return False
