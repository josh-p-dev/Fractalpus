"""Loopback-ONLY HTTP server with per-session token authentication."""

from __future__ import annotations

import hmac
import ipaddress
import json
import secrets
import socket
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from fractalpus.mission_control.data import (
    collect_cost_status,
    collect_handoffs_status,
    collect_snapshot,
    collect_substrates_status,
    collect_swarm_status,
)
from fractalpus.mission_control.html import render_dashboard_html

STRICT_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


def is_loopback_host(host: str) -> bool:
    """Return True strictly for literal loopback IP addresses (``127.0.0.1`` or ``::1``)."""
    candidate = str(host or "").strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate not in STRICT_LOOPBACK_HOSTS:
        return False
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def validate_loopback_host(host: str) -> str:
    """Validate and normalize host, raising ``ValueError`` for any non-loopback address."""
    candidate = str(host or "").strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not is_loopback_host(candidate):
        raise ValueError(
            f"Refusing to bind Mission Control server to non-loopback host {host!r}. "
            "Only '127.0.0.1' and '::1' are permitted."
        )
    return candidate


def generate_session_token() -> str:
    """Generate a cryptographically random per-session bearer token."""
    return secrets.token_urlsafe(32)


def _extract_request_token(headers: Any, query_params: dict[str, list[str]]) -> str:
    auth_header = str(headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    custom_header = str(headers.get("X-Fractalpus-Token") or "").strip()
    if custom_header:
        return custom_header
    token_values = query_params.get("token")
    if token_values and token_values[0].strip():
        return token_values[0].strip()
    return ""


def _tokens_match(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


class CockpitHTTPServer(ThreadingHTTPServer):
    """Threaded loopback-only HTTP server storing session token and repo root."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        repo_root: Path,
        session_token: str,
        include_prs: bool = True,
    ) -> None:
        host = validate_loopback_host(server_address[0])
        if ":" in host:
            self.address_family = socket.AF_INET6
        else:
            self.address_family = socket.AF_INET
        self.repo_root = repo_root
        self.session_token = session_token
        self.include_prs = include_prs
        super().__init__((host, int(server_address[1])), handler_class)


class _CockpitRequestHandler(BaseHTTPRequestHandler):
    server: CockpitHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout/stderr clean during interactive sessions and tests.
        return

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, indent=2, default=str).encode("utf-8")
        self._send_bytes(status, raw, content_type="application/json; charset=utf-8")

    def _is_authorized(self, query_params: dict[str, list[str]]) -> bool:
        provided = _extract_request_token(self.headers, query_params)
        return _tokens_match(provided, self.server.session_token)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query_params = parse_qs(parsed.query)

        if path.startswith("/api/"):
            if not self._is_authorized(query_params):
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "error": "Unauthorized: missing or invalid session token"},
                )
                return
            if path == "/api/snapshot":
                self._send_json(
                    HTTPStatus.OK,
                    collect_snapshot(self.server.repo_root, include_prs=self.server.include_prs),
                )
                return
            if path == "/api/swarm":
                self._send_json(HTTPStatus.OK, collect_swarm_status(self.server.repo_root))
                return
            if path == "/api/substrates":
                self._send_json(HTTPStatus.OK, collect_substrates_status(self.server.repo_root))
                return
            if path == "/api/cost":
                self._send_json(HTTPStatus.OK, collect_cost_status(self.server.repo_root))
                return
            if path == "/api/handoffs":
                self._send_json(
                    HTTPStatus.OK,
                    collect_handoffs_status(
                        self.server.repo_root,
                        include_prs=self.server.include_prs,
                    ),
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})
            return

        if path in {"/", "/index.html"}:
            if not self._is_authorized(query_params):
                self._send_bytes(
                    HTTPStatus.UNAUTHORIZED,
                    b"401 Unauthorized: open the printed loopback URL with ?token=<session_token>\n",
                    content_type="text/plain; charset=utf-8",
                )
                return
            snapshot = collect_snapshot(self.server.repo_root, include_prs=self.server.include_prs)
            html = render_dashboard_html(
                session_token=self.server.session_token,
                initial_snapshot=snapshot,
            )
            self._send_bytes(
                HTTPStatus.OK,
                html.encode("utf-8"),
                content_type="text/html; charset=utf-8",
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})


def create_cockpit_server(
    repo_root: Path | str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    token: str | None = None,
    include_prs: bool = True,
) -> tuple[CockpitHTTPServer, str, str]:
    """Create a loopback-only cockpit HTTP server and return ``(server, url, token)``."""
    safe_host = validate_loopback_host(host)
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    session_token = token if token is not None else generate_session_token()
    server = CockpitHTTPServer(
        (safe_host, int(port)),
        _CockpitRequestHandler,
        repo_root=root,
        session_token=session_token,
        include_prs=include_prs,
    )
    bound_host, bound_port = server.server_address[0], server.server_address[1]
    url_host = f"[{bound_host}]" if ":" in str(bound_host) else str(bound_host)
    url = f"http://{url_host}:{bound_port}/?token={session_token}"
    return server, url, session_token
