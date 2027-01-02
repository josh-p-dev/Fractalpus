"""Zero-dependency pure-stdlib loopback Streamable HTTP transport for MCP.

Security invariants:
- Binds strictly to ``127.0.0.1`` (fails closed with ``ValueError`` on
  ``0.0.0.0`` or any non-loopback host).
- Requires per-session authorization header verified with constant-time
  ``hmac.compare_digest`` (HTTP ``401`` when missing or invalid).
- Validates present ``Origin`` header against an explicit loopback/trusted
  allowlist (HTTP ``403`` on disallowed origin; absent ``Origin`` is allowed
  for non-browser CLI clients).
- Emits ``Mcp-Session-Id`` on ``POST /mcp`` responses.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
from collections.abc import Iterable
from http import HTTPStatus
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from .server import JSONRPC_PARSE_ERROR, MCPServer, _error_response

if TYPE_CHECKING:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOOPBACK_HOST = "127.0.0.1"
MCP_HTTP_PATH = "/mcp"
SESSION_HEADER = "Mcp-Session-Id"


def _validate_loopback_host(host: str) -> str:
    """Refuse non-loopback bind addresses (fail closed)."""
    if not isinstance(host, str) or host.strip() != LOOPBACK_HOST:
        raise ValueError(
            f"Refusing to bind MCP HTTP transport to non-loopback host {host!r}; "
            f"only {LOOPBACK_HOST!r} is permitted."
        )
    return LOOPBACK_HOST


def _normalize_origin(origin: str) -> str:
    return origin.strip().rstrip("/").lower()


def _extract_bearer_or_raw_token(header_value: str | None) -> str:
    if not header_value:
        return ""
    stripped = header_value.strip()
    if stripped.lower().startswith("bearer "):
        return stripped[7:].strip()
    return stripped


def _make_server(
    server_address: tuple[str, int],
    handler_cls: type[BaseHTTPRequestHandler],
    *,
    mcp_server: MCPServer,
    auth_token: str,
    session_id: str,
    allowed_origins: frozenset[str],
) -> ThreadingHTTPServer:
    from http.server import ThreadingHTTPServer

    class _LoopbackMCPHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def __init__(self) -> None:
            super().__init__(server_address, handler_cls)
            self.mcp_server = mcp_server
            self.auth_token = auth_token
            self.session_id = session_id
            self.allowed_origins = allowed_origins

    return _LoopbackMCPHTTPServer()


def _make_handler() -> type[BaseHTTPRequestHandler]:
    from http.server import BaseHTTPRequestHandler

    class MCPStreamableHTTPHandler(BaseHTTPRequestHandler):
        server: Any

        def log_message(self, format: str, *args: Any) -> None:
            # Silence default stderr logging for clean stdio/test output.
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
            include_session: bool = False,
        ) -> None:
            body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if include_session:
                self.send_header(SESSION_HEADER, self.server.session_id)
            self.end_headers()
            self.wfile.write(body)

        def _check_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None or not origin.strip():
                # Non-browser CLI clients legitimately omit Origin.
                return True
            normalized = _normalize_origin(origin)
            return normalized in self.server.allowed_origins

        def _check_auth(self) -> bool:
            presented = _extract_bearer_or_raw_token(self.headers.get("Authorization"))
            if not presented:
                return False
            return hmac.compare_digest(
                presented.encode("utf-8"),
                self.server.auth_token.encode("utf-8"),
            )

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

            if not self._check_auth():
                self._drain_request_body()
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"error": "Missing or invalid authorization token"},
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
                    include_session=True,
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
                    include_session=True,
                )
                return

            response = self.server.mcp_server.handle_message(payload)
            if response is None:
                self.send_response(HTTPStatus.ACCEPTED)
                self.send_header(SESSION_HEADER, self.server.session_id)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            self._send_json(HTTPStatus.OK, response, include_session=True)

    return MCPStreamableHTTPHandler


class MCPStreamableHTTPTransport:
    """Lifecycle wrapper for a loopback-only MCP Streamable HTTP server."""

    def __init__(
        self,
        mcp_server: MCPServer,
        *,
        host: str = LOOPBACK_HOST,
        port: int = 0,
        auth_token: str | None = None,
        session_id: str | None = None,
        allowed_origins: Iterable[str] | None = None,
    ) -> None:
        self.host = _validate_loopback_host(host)
        self.requested_port = int(port)
        self.mcp_server = mcp_server
        self.auth_token = auth_token if auth_token is not None else secrets.token_urlsafe(32)
        self.session_id = session_id if session_id is not None else secrets.token_hex(16)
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

    def start(self) -> MCPStreamableHTTPTransport:
        if self._httpd is not None:
            return self
        httpd = _make_server(
            (self.host, self.requested_port),
            _make_handler(),
            mcp_server=self.mcp_server,
            auth_token=self.auth_token,
            session_id=self.session_id,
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
            name="fractalpus-mcp-http",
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
