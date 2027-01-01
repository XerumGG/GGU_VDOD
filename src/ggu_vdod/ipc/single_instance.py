"""Single-instance IPC guard backed by Qt QLocalServer/QLocalSocket."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import Iterable

logger = logging.getLogger(__name__)


def compute_instance_socket_name(config_dir: str | os.PathLike[str]) -> str:
    """Compute a deterministic IPC socket name scoped to ``os.path.abspath(config_dir)``."""
    normalized = os.path.abspath(os.fspath(config_dir))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return f"ggu-vdod-{digest}"


try:
    from PySide6.QtCore import QCoreApplication, QObject, Signal
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    _LOCAL_SOCKET_ERROR = QLocalSocket.LocalSocketError
    _LOCAL_SOCKET_STATE = QLocalSocket.LocalSocketState
except ImportError:  # pragma: no cover - allows pure-Python import of compute_instance_socket_name
    QCoreApplication = None  # type: ignore[assignment]
    QObject = object  # type: ignore[assignment,misc]
    Signal = None  # type: ignore[assignment]
    QLocalServer = None  # type: ignore[assignment]
    QLocalSocket = None  # type: ignore[assignment]
    _LOCAL_SOCKET_ERROR = None  # type: ignore[assignment]
    _LOCAL_SOCKET_STATE = None  # type: ignore[assignment]


if Signal is not None:

    class SingleInstanceGuard(QObject):
        """Coordinate a single primary GUI instance per isolated profile/config directory."""

        urls_received = Signal(list)
        open_in_converter_requested = Signal(list)
        focus_requested = Signal()

        def __init__(self, socket_name: str, parent: QObject | None = None):
            super().__init__(parent)
            clean_name = str(socket_name or "").strip()
            if not clean_name:
                raise ValueError("socket_name must be a non-empty string")
            self._socket_name = clean_name
            self._server: QLocalServer | None = None
            self._clients: set[QLocalSocket] = set()

        @property
        def socket_name(self) -> str:
            """Return the local server/pipe name managed by this guard."""
            return self._socket_name

        @property
        def is_listening(self) -> bool:
            """Return True when this guard actively holds the primary server lock."""
            return bool(self._server is not None and self._server.isListening())

        @property
        def full_server_name(self) -> str:
            """Return the active OS pipe/socket endpoint (e.g. ``\\\\.\\pipe\\<name>`` on Windows)."""
            if self._server is not None and self._server.isListening():
                full = str(self._server.fullServerName() or "").strip()
                if full:
                    return full
            if os.name == "nt":
                return rf"\\.\pipe\{self._socket_name}"
            return self._socket_name

        def try_acquire_or_forward(
            self,
            urls: Iterable[str] | None = None,
            focus: bool = True,
            timeout_ms: int = 1200,
        ) -> bool:
            """Acquire the primary lock or forward CLI args to the existing primary instance."""
            if self.is_listening:
                return True

            clean_urls = [str(u).strip() for u in (urls or []) if str(u or "").strip()]
            payload = {
                "action": "enqueue" if clean_urls else "focus",
                "urls": clean_urls,
                "focus": bool(focus),
            }

            forwarded, probe_error = self._probe_and_forward(payload, timeout_ms=timeout_ms)
            if forwarded:
                return False

            if probe_error == _LOCAL_SOCKET_ERROR.ConnectionRefusedError:
                QLocalServer.removeServer(self._socket_name)

            server = QLocalServer(self)
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            server.newConnection.connect(self._on_new_connection)
            if not server.listen(self._socket_name):
                # Re-check whether a competing startup won the race while we were listening.
                forwarded_retry, retry_error = self._probe_and_forward(payload, timeout_ms=timeout_ms)
                if forwarded_retry:
                    server.deleteLater()
                    return False
                if retry_error == _LOCAL_SOCKET_ERROR.ConnectionRefusedError:
                    QLocalServer.removeServer(self._socket_name)
                    if server.listen(self._socket_name):
                        self._server = server
                        return True
                error_msg = server.errorString()
                server.deleteLater()
                raise RuntimeError(
                    f"Failed to listen on single-instance socket '{self._socket_name}': {error_msg}"
                )

            self._server = server
            return True

        def _probe_and_forward(
            self,
            payload: dict,
            timeout_ms: int = 1200,
        ) -> tuple[bool, object]:
            wait_ms = max(50, int(timeout_ms))
            probe = QLocalSocket()
            try:
                probe.connectToServer(self._socket_name)
                if probe.waitForConnected(wait_ms):
                    self._send_payload_and_wait_ack(probe, payload, timeout_ms=wait_ms)
                    return True, None
                return False, probe.error()
            finally:
                try:
                    if probe.state() != _LOCAL_SOCKET_STATE.UnconnectedState:
                        probe.abort()
                except Exception:
                    pass
                probe.deleteLater()

        def _send_payload_and_wait_ack(
            self,
            probe: QLocalSocket,
            payload: dict,
            timeout_ms: int,
        ) -> bool:
            encoded = (json.dumps(payload) + "\n").encode("utf-8")
            probe.write(encoded)
            probe.flush()

            app = QCoreApplication.instance()
            deadline = time.monotonic() + (max(100, int(timeout_ms)) / 1000.0)
            reply = bytearray()

            while time.monotonic() < deadline:
                if probe.bytesToWrite() > 0:
                    if app is not None:
                        app.processEvents()
                    else:
                        probe.waitForBytesWritten(20)
                if probe.bytesAvailable():
                    reply.extend(bytes(probe.readAll()))
                    if b"OK" in reply:
                        break
                if app is not None:
                    app.processEvents()
                    if probe.bytesAvailable():
                        continue
                if (
                    probe.state() == _LOCAL_SOCKET_STATE.UnconnectedState
                    and not probe.bytesAvailable()
                ):
                    break
                probe.waitForReadyRead(20)

            if probe.bytesAvailable():
                reply.extend(bytes(probe.readAll()))
            if probe.state() != _LOCAL_SOCKET_STATE.UnconnectedState:
                probe.disconnectFromServer()
            return b"OK" in reply

        def _on_new_connection(self) -> None:
            if self._server is None:
                return
            while self._server.hasPendingConnections():
                client = self._server.nextPendingConnection()
                if client is None:
                    continue
                self._clients.add(client)
                buffer = bytearray()
                state = {"handled": False}

                def _cleanup(sock: QLocalSocket = client) -> None:
                    self._clients.discard(sock)
                    sock.deleteLater()

                def _read_ready(
                    sock: QLocalSocket = client,
                    buf: bytearray = buffer,
                    flag: dict = state,
                ) -> None:
                    if flag["handled"]:
                        if sock.bytesAvailable():
                            sock.readAll()
                        return
                    if sock.bytesAvailable():
                        buf.extend(bytes(sock.readAll()))
                    if not buf:
                        return

                    if b"\n" in buf:
                        raw_bytes, _, _ = bytes(buf).partition(b"\n")
                    else:
                        try:
                            json.loads(bytes(buf).decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            return
                        raw_bytes = bytes(buf)

                    flag["handled"] = True
                    buf.clear()
                    self._dispatch_message(raw_bytes)
                    sock.write(b"OK")
                    sock.flush()
                    if sock.state() != _LOCAL_SOCKET_STATE.UnconnectedState:
                        sock.disconnectFromServer()

                client.readyRead.connect(_read_ready)
                client.disconnected.connect(_cleanup)
                if client.bytesAvailable():
                    _read_ready()

        def _dispatch_message(self, raw_bytes: bytes) -> None:
            text = raw_bytes.decode("utf-8", errors="replace").strip()
            if not text:
                return
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                logger.warning("Ignoring malformed IPC payload on %s: %s", self._socket_name, exc)
                return
            if not isinstance(payload, dict):
                return

            op = str(payload.get("op") or "").strip().lower()
            if op == "open_in_converter":
                raw_paths = payload.get("paths") or []
                if isinstance(raw_paths, (str, bytes)):
                    raw_paths = [raw_paths]
                clean_paths = [str(p).strip() for p in raw_paths if str(p or "").strip()]
                if clean_paths:
                    self.open_in_converter_requested.emit(clean_paths)
                if bool(payload.get("focus", True)):
                    self.focus_requested.emit()
                return

            raw_urls = payload.get("urls") or []
            if isinstance(raw_urls, (str, bytes)):
                raw_urls = [raw_urls]
            clean_urls = [str(u).strip() for u in raw_urls if str(u or "").strip()]
            if clean_urls:
                self.urls_received.emit(clean_urls)

            action = str(payload.get("action") or "").strip().lower()
            should_focus = bool(payload.get("focus", not clean_urls)) or action == "focus"
            if should_focus:
                self.focus_requested.emit()

        def close(self) -> None:
            """Stop accepting new connections and remove any owned server socket."""
            for client in list(self._clients):
                try:
                    if client.state() != _LOCAL_SOCKET_STATE.UnconnectedState:
                        client.abort()
                except Exception:
                    pass
                try:
                    client.deleteLater()
                except Exception:
                    pass
            self._clients.clear()

            server = self._server
            self._server = None
            if server is not None:
                try:
                    server.close()
                except Exception:
                    pass
                try:
                    QLocalServer.removeServer(self._socket_name)
                except Exception:
                    pass
                try:
                    server.deleteLater()
                except Exception:
                    pass
