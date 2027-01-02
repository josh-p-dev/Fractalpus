"""Multi-session loopback MCP Streamable HTTP multiplexer.

Provides CNSA 2.0 ``SHA-384`` per-session token digests, constant-time
``hmac.compare_digest`` validation, thread-safe per-session context and
subscription isolation, clean per-session revocation, and dual-key
grace-window token rotation with zero dropped in-flight requests.

Zero invented concurrency caps: session count is governed strictly by
available memory and transport backpressure.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from http import HTTPStatus
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from .http_transport import (
    LOOPBACK_HOST,
    MCP_HTTP_PATH,
    SESSION_HEADER,
    _extract_bearer_or_raw_token,
    _normalize_origin,
    _validate_loopback_host,
)
from .server import JSONRPC_PARSE_ERROR, MCPServer, _error_response

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN_BYTES_LEN = 48  # 384-bit entropy for SHA-384 / CNSA 2.0 alignment.
DEFAULT_GRACE_SECONDS = 30.0


def generate_session_token() -> str:
    """Generate a 384-bit cryptographically random session token."""
    return secrets.token_bytes(TOKEN_BYTES_LEN).hex()


def hash_session_token(raw_token: str) -> bytes:
    """Return the raw ``SHA-384`` digest of a session token."""
    return hashlib.sha384(raw_token.encode("utf-8")).digest()


@dataclass
class SessionRecord:
    """Isolated state for a single multiplexed MCP client session."""

    session_id: str
    primary_digest: bytes
    created_at: float
    previous_digest: bytes | None = None
    previous_expires_at: float | None = None
    revoked: bool = False
    rotated_at: float | None = None
    rotation_count: int = 0
    context: dict[str, Any] = field(default_factory=dict)
    subscriptions: set[str] = field(default_factory=set)

    def matches_digest(self, candidate_digest: bytes, now: float) -> bool:
        """Validate a candidate ``SHA-384`` digest using constant-time comparison."""
        if self.revoked:
            return False
        primary_ok = hmac.compare_digest(candidate_digest, self.primary_digest)
        previous_ok = False
        if self.previous_digest is not None and self.previous_expires_at is not None:
            if now < self.previous_expires_at:
                previous_ok = hmac.compare_digest(
                    candidate_digest, self.previous_digest
                )
            else:
                self.previous_digest = None
                self.previous_expires_at = None
        return primary_ok or previous_ok


class SessionMultiplexer:
    """Thread-safe registry of isolated MCP sessions with SHA-384 auth tokens."""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._lock = threading.RLock()
        self._sessions: dict[str, SessionRecord] = {}

    def create_session(
        self,
        *,
        session_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Register a new isolated session and return ``(session_id, raw_token)``."""
        sid = session_id if session_id is not None else secrets.token_hex(16)
        raw_token = generate_session_token()
        digest = hash_session_token(raw_token)
        now = self._clock()
        isolated_context = dict(context) if context is not None else {}
        with self._lock:
            if sid in self._sessions and not self._sessions[sid].revoked:
                raise ValueError(f"Active session already exists: {sid!r}")
            self._sessions[sid] = SessionRecord(
                session_id=sid,
                primary_digest=digest,
                created_at=now,
                context=isolated_context,
            )
        return sid, raw_token

    def rotate_token(
        self,
        session_id: str,
        *,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
    ) -> str:
        """Rotate a session's token with a dual-key grace window.

        The new token is valid immediately. The outgoing token remains valid
        strictly until ``clock() + grace_seconds``, ensuring zero dropped
        in-flight requests during rotation.
        """
        if grace_seconds < 0:
            raise ValueError(f"grace_seconds must be non-negative, got {grace_seconds}")
        new_token = generate_session_token()
        new_digest = hash_session_token(new_token)
        now = self._clock()
        with self._lock:
            record = self._sessions.get(session_id)
            if record is None or record.revoked:
                raise KeyError(f"Active session not found: {session_id!r}")
            record.previous_digest = record.primary_digest
            record.previous_expires_at = now + grace_seconds
            record.primary_digest = new_digest
            record.rotated_at = now
            record.rotation_count += 1
        return new_token

    def authenticate(
        self,
        raw_token: str,
        *,
        session_id: str | None = None,
    ) -> SessionRecord | None:
        """Authenticate a presented token in constant time.

        If ``session_id`` is provided, the token must belong to that exact
        active session. Otherwise, all active sessions are checked.
        """
        if not raw_token:
            return None
        candidate_digest = hash_session_token(raw_token)
        now = self._clock()
        with self._lock:
            if session_id is not None:
                record = self._sessions.get(session_id)
                if record is None:
                    return None
                return record if record.matches_digest(candidate_digest, now) else None
            matched: SessionRecord | None = None
            for record in self._sessions.values():
                if record.matches_digest(candidate_digest, now) and matched is None:
                    matched = record
            return matched

    def revoke_session(self, session_id: str) -> bool:
        """Revoke a single session without affecting any other session."""
        with self._lock:
            record = self._sessions.get(session_id)
            if record is None or record.revoked:
                return False
            record.revoked = True
            record.primary_digest = b""
            record.previous_digest = None
            record.previous_expires_at = None
            record.context.clear()
            record.subscriptions.clear()
            return True

    def active_session_ids(self) -> list[str]:
        """Return a snapshot list of non-revoked session IDs."""
        with self._lock:
            return [sid for sid, rec in self._sessions.items() if not rec.revoked]

    def get_context(self, session_id: str) -> dict[str, Any]:
        """Return a shallow copy of the session's isolated context."""
        with self._lock:
            record = self._require_active(session_id)
            return dict(record.context)

    def set_context(self, session_id: str, key: str, value: Any) -> None:
        """Set a single key in the session's isolated context."""
        with self._lock:
            record = self._require_active(session_id)
            record.context[key] = value

    def subscribe(self, session_id: str, topic: str) -> None:
        """Subscribe a session to a topic in its isolated subscription set."""
        with self._lock:
            record = self._require_active(session_id)
            record.subscriptions.add(topic)

    def unsubscribe(self, session_id: str, topic: str) -> None:
        """Remove a topic from a session's isolated subscription set."""
        with self._lock:
            record = self._require_active(session_id)
            record.subscriptions.discard(topic)

    def get_subscriptions(self, session_id: str) -> frozenset[str]:
        """Return a snapshot of the session's isolated subscriptions."""
        with self._lock:
            record = self._require_active(session_id)
            return frozenset(record.subscriptions)

    def _require_active(self, session_id: str) -> SessionRecord:
        record = self._sessions.get(session_id)
        if record is None or record.revoked:
            raise KeyError(f"Active session not found: {session_id!r}")
        return record


def _make_multiplexed_server(
    server_address: tuple[str, int],
    handler_cls: type[BaseHTTPRequestHandler],
    *,
    mcp_server: MCPServer,
    multiplexer: SessionMultiplexer,
    allowed_origins: frozenset[str],
) -> ThreadingHTTPServer:
    from http.server import ThreadingHTTPServer

    class _MultiplexedLoopbackHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 256

        def __init__(self) -> None:
            super().__init__(server_address, handler_cls)
            self.mcp_server = mcp_server
            self.multiplexer = multiplexer
            self.allowed_origins = allowed_origins

    return _MultiplexedLoopbackHTTPServer()


def _make_multiplexed_handler() -> type[BaseHTTPRequestHandler]:
    from http.server import BaseHTTPRequestHandler

    class MultiplexedMCPHTTPHandler(BaseHTTPRequestHandler):
        server: Any

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _drain_request_body(self) -> None:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return
            try:
                remaining = int(raw_len)
            except ValueError:
                return
            if remaining > 0:
                self.rfile.read(remaining)

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any],
            *,
            session_id: str | None = None,
        ) -> None:
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if session_id is not None:
                self.send_header(SESSION_HEADER, session_id)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def _check_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None or not origin.strip():
                return True
            return _normalize_origin(origin) in self.server.allowed_origins

        def _authenticate_request(self) -> SessionRecord | None:
            presented = _extract_bearer_or_raw_token(self.headers.get("Authorization"))
            if not presented:
                return None
            header_sid = self.headers.get(SESSION_HEADER)
            sid = header_sid.strip() if header_sid and header_sid.strip() else None
            return self.server.multiplexer.authenticate(presented, session_id=sid)

        def do_POST(self) -> None:
            if self.path != MCP_HTTP_PATH:
                self._drain_request_body()
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": f"Not found: {self.path}"},
                )
                return

            if not self._check_origin():
                self._drain_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "Origin not allowed"},
                )
                return

            session = self._authenticate_request()
            if session is None:
                self._drain_request_body()
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": "Missing, invalid, expired, or revoked session token"},
                )
                return

            content_length_raw = self.headers.get("Content-Length", "0")
            try:
                content_length = int(content_length_raw)
            except ValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    _error_response(
                        None,
                        JSONRPC_PARSE_ERROR,
                        "Invalid Content-Length header.",
                    ),
                    session_id=session.session_id,
                )
                return

            raw_body = self.rfile.read(content_length)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    _error_response(
                        None,
                        JSONRPC_PARSE_ERROR,
                        f"Parse error: {exc}",
                    ),
                    session_id=session.session_id,
                )
                return

            response = self.server.mcp_server.handle_message(payload)
            if response is None:
                self.send_response(HTTPStatus.ACCEPTED)
                self.send_header(SESSION_HEADER, session.session_id)
                self.send_header("Content-Length", "0")
                self.end_headers()
                self.wfile.flush()
                return

            self._send_json(
                HTTPStatus.OK,
                response,
                session_id=session.session_id,
            )

    return MultiplexedMCPHTTPHandler


class MultiplexedMCPHTTPTransport:
    """Loopback-only multi-session MCP Streamable HTTP server."""

    def __init__(
        self,
        mcp_server: MCPServer,
        *,
        multiplexer: SessionMultiplexer | None = None,
        host: str = LOOPBACK_HOST,
        port: int = 0,
        allowed_origins: Iterable[str] | None = None,
    ) -> None:
        self.host = _validate_loopback_host(host)
        self.requested_port = int(port)
        self.mcp_server = mcp_server
        self.multiplexer = (
            multiplexer if multiplexer is not None else SessionMultiplexer()
        )
        base_origins = {
            _normalize_origin("http://127.0.0.1"),
            _normalize_origin("http://localhost"),
        }
        if allowed_origins is not None:
            for item in allowed_origins:
                base_origins.add(_normalize_origin(item))
        self._allowed_origins = frozenset(base_origins)
        self._httpd: Any = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self.requested_port
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}{MCP_HTTP_PATH}"

    def start(self) -> MultiplexedMCPHTTPTransport:
        if self._httpd is not None:
            return self
        httpd = _make_multiplexed_server(
            (self.host, self.requested_port),
            _make_multiplexed_handler(),
            mcp_server=self.mcp_server,
            multiplexer=self.multiplexer,
            allowed_origins=self._allowed_origins,
        )
        bound_port = int(httpd.server_address[1])
        httpd.allowed_origins = frozenset(
            set(self._allowed_origins)
            | {
                _normalize_origin(f"http://127.0.0.1:{bound_port}"),
                _normalize_origin(f"http://localhost:{bound_port}"),
            }
        )
        thread = threading.Thread(
            target=httpd.serve_forever,
            name="fractalpus-mcp-multiplexed-http",
            daemon=True,
        )
        self._httpd = httpd
        self._thread = thread
        thread.start()
        return self

    def stop(self) -> None:
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()
