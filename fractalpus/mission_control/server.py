"""Loopback-ONLY HTTP server with per-session token authentication."""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import secrets
import socket
import tempfile
import time
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from fractalpus.mission_control.data import (
    LiveMissionFeed,
    collect_cost_status,
    collect_handoffs_status,
    collect_snapshot,
    collect_substrates_status,
    collect_swarm_status,
)
from fractalpus.mission_control.html import render_dashboard_html
from fractalpus.mission_control.multi_repo_cockpit import (
    MultiRepoSSEMultiplexer,
    collect_multi_repo_cockpit,
)
from fractalpus.security.rbac import AuthDecision, RBACTokenRegistry

STRICT_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
ALLOWED_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
NO_CACHE_CONTROL = "no-store, no-cache, must-revalidate, max-age=0"
AUTH_COOKIE_NAME = "fractalpus_token"
MUTATION_ACTION_PATHS = {
    "/api/actions/approve": "approve",
    "/api/actions/pause": "pause",
    "/api/actions/rollback": "rollback",
}
ADMIN_ACTION_PATHS = {
    "/api/admin/policy/rotate": "policy_rotate",
}
AUDIT_LOG_RELPATH = Path(".ops") / "cockpit_action_audit.jsonl"
LEASE_STATE_RELPATH = Path(".ops") / "cockpit_lease_state.json"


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


def is_allowed_loopback_origin(origin: str) -> bool:
    """Return True strictly for literal loopback origins (http/https on 127.0.0.1, localhost, or ::1)."""
    raw = str(origin or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").strip().lower()
    if host not in ALLOWED_ORIGIN_HOSTS:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    return port is None or (1 <= port <= 65535)


def _extract_cookie_token(headers: Any) -> str:
    cookie_header = str(headers.get("Cookie") or "").strip()
    if not cookie_header:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:  # noqa: BLE001
        return ""
    morsel = jar.get(AUTH_COOKIE_NAME)
    if morsel is None:
        return ""
    return str(morsel.value or "").strip()


def _extract_mutation_token(headers: Any) -> str:
    """Extract mutation auth token from headers/cookies ONLY (never from query string)."""
    auth_header = str(headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    custom_header = str(headers.get("X-Fractalpus-Token") or "").strip()
    if custom_header:
        return custom_header
    return _extract_cookie_token(headers)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    raw = (json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)


def _atomic_append_audit_entry(audit_path: Path, entry: dict[str, Any]) -> None:
    existing = audit_path.read_bytes() if audit_path.is_file() else b""
    line = (json.dumps(entry, separators=(",", ":"), sort_keys=True, default=str) + "\n").encode("utf-8")
    _atomic_write_bytes(audit_path, existing + line)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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


def _parse_non_negative_int(raw: Any, *, default: int = 0) -> int:
    if raw is None:
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(value, 0)


def _parse_optional_positive_int(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _parse_bool_flag(raw: Any) -> bool:
    if raw is None:
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _format_sse_frame(event_id: int | str, event_name: str, payload: Any) -> bytes:
    safe_event = str(event_name or "message").replace("\r", "").replace("\n", "")
    safe_id = str(event_id).replace("\r", "").replace("\n", "")
    data_json = json.dumps(payload, separators=(",", ":"), default=str)
    frame = f"id: {safe_id}\nevent: {safe_event}\ndata: {data_json}\n\n"
    return frame.encode("utf-8")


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
        workspace_roots: Sequence[Path | str] | None = None,
        token_registry: RBACTokenRegistry | None = None,
    ) -> None:
        host = validate_loopback_host(server_address[0])
        if ":" in host:
            self.address_family = socket.AF_INET6
        else:
            self.address_family = socket.AF_INET
        self.repo_root = repo_root
        self.session_token = session_token
        self.token_registry = (
            token_registry
            if token_registry is not None
            else RBACTokenRegistry.create_default(session_token)
        )
        self.include_prs = include_prs
        self.workspace_roots = list(workspace_roots) if workspace_roots is not None else None
        self.live_feed = LiveMissionFeed(repo_root=repo_root)
        super().__init__((host, int(server_address[1])), handler_class)


class _CockpitRequestHandler(BaseHTTPRequestHandler):
    server: CockpitHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout/stderr clean during interactive sessions and tests.
        return

    def _send_no_cache_headers(self) -> None:
        self.send_header("Cache-Control", NO_CACHE_CONTROL)
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")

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
        self._send_no_cache_headers()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, indent=2, default=str).encode("utf-8")
        self._send_bytes(status, raw, content_type="application/json; charset=utf-8")

    def _handle_sse_stream(self, query_params: dict[str, list[str]]) -> None:
        since_raw = (query_params.get("since_seq") or [None])[0]
        if since_raw is None:
            since_raw = self.headers.get("Last-Event-ID")
        cursor = _parse_non_negative_int(since_raw, default=0)

        once = _parse_bool_flag((query_params.get("once") or [None])[0])
        max_events = _parse_optional_positive_int((query_params.get("max_events") or [None])[0])
        poll_interval_raw = (query_params.get("poll_interval_ms") or [None])[0]
        poll_interval_ms = max(10, _parse_non_negative_int(poll_interval_raw, default=100))
        bounded = once or (max_events is not None)

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self._send_no_cache_headers()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Accel-Buffering", "no")
        if bounded:
            self.send_header("Connection", "close")
        self.end_headers()

        emitted = 0
        try:
            while True:
                delta = self.server.live_feed.poll_delta(since_seq=cursor)
                events = delta.get("events") or []
                latest_seq = _parse_non_negative_int(delta.get("latest_seq"), default=cursor)

                if events:
                    for ev in events:
                        if not isinstance(ev, dict):
                            continue
                        ev_seq = _parse_non_negative_int(ev.get("seq"), default=latest_seq)
                        category = str(ev.get("category") or "message")
                        self.wfile.write(_format_sse_frame(ev_seq, category, ev))
                        self.wfile.flush()
                        emitted += 1
                        cursor = max(cursor, ev_seq)
                        if max_events is not None and emitted >= max_events:
                            return
                    cursor = max(cursor, latest_seq)
                elif once:
                    summary_payload = {
                        "schema_version": delta.get("schema_version", ""),
                        "seq": latest_seq,
                        "category": "summary",
                        "timestamp_utc": delta.get("generated_utc", ""),
                        "counts": delta.get("counts") or {},
                        "summary": delta.get("summary", ""),
                    }
                    self.wfile.write(_format_sse_frame(latest_seq, "summary", summary_payload))
                    self.wfile.flush()
                    return

                if once:
                    return
                if max_events is not None and emitted >= max_events:
                    return
                time.sleep(poll_interval_ms / 1000.0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _handle_multi_repo_sse_stream(self, query_params: dict[str, list[str]]) -> None:
        since_raw = (query_params.get("since_seq") or [None])[0]
        if since_raw is None:
            since_raw = self.headers.get("Last-Event-ID")
        cursor = _parse_non_negative_int(since_raw, default=0)

        once = _parse_bool_flag((query_params.get("once") or [None])[0])
        max_events = _parse_optional_positive_int((query_params.get("max_events") or [None])[0])
        poll_interval_raw = (query_params.get("poll_interval_ms") or [None])[0]
        poll_interval_ms = max(10, _parse_non_negative_int(poll_interval_raw, default=100))
        bounded = once or (max_events is not None)

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self._send_no_cache_headers()
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Accel-Buffering", "no")
        if bounded:
            self.send_header("Connection", "close")
        self.end_headers()

        mux = MultiRepoSSEMultiplexer(
            workspace_roots=self.server.workspace_roots,
            include_prs=self.server.include_prs,
        )
        try:
            for frame in mux.iter_sse_frames(
                since_seq=cursor,
                once=once,
                max_events=max_events,
                poll_interval_ms=poll_interval_ms,
            ):
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _authorize_capability(
        self,
        query_params: dict[str, list[str]],
        capability: str,
        *,
        allow_query_token: bool = True,
    ) -> AuthDecision:
        if allow_query_token:
            provided = _extract_request_token(self.headers, query_params)
        else:
            provided = _extract_mutation_token(self.headers)
        # Never trust unsigned headers such as X-Role; derive scope strictly from registry.
        return self.server.token_registry.authorize(provided, capability)

    def _is_authorized(self, query_params: dict[str, list[str]]) -> bool:
        return self._authorize_capability(query_params, "read").allowed

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        action = MUTATION_ACTION_PATHS.get(path)
        admin_action = ADMIN_ACTION_PATHS.get(path)
        if action is None and admin_action is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"Unknown endpoint: {path}"})
            return

        origin = str(self.headers.get("Origin") or "").strip()
        if not is_allowed_loopback_origin(origin):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "error": "Forbidden: missing or non-loopback Origin header"},
            )
            return

        required_capability = (
            f"actions:{action}" if action is not None else f"admin:{admin_action}"
        )
        decision = self._authorize_capability({}, required_capability, allow_query_token=False)
        if not decision.allowed:
            self._send_json(
                decision.status_code,
                {
                    "ok": False,
                    "error": decision.error_code,
                    "message": decision.message,
                },
            )
            return

        if admin_action is not None:
            audit_id = uuid.uuid4().hex
            timestamp_utc = _utc_now_iso()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "action": admin_action,
                    "audit_id": audit_id,
                    "timestamp_utc": timestamp_utc,
                },
            )
            return

        content_length_raw = self.headers.get("Content-Length")
        body_data: dict[str, Any] = {}
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length header"})
                return
            if content_length > 0:
                raw_body = self.rfile.read(content_length)
                try:
                    decoded = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid JSON body"})
                    return
                if not isinstance(decoded, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON body must be an object"})
                    return
                body_data = decoded

        audit_id = uuid.uuid4().hex
        timestamp_utc = _utc_now_iso()
        audit_path = self.server.repo_root / AUDIT_LOG_RELPATH
        lease_path = self.server.repo_root / LEASE_STATE_RELPATH

        audit_entry: dict[str, Any] = {
            "audit_id": audit_id,
            "action": action,
            "path": path,
            "origin": origin,
            "timestamp_utc": timestamp_utc,
            "payload": body_data,
        }
        lease_state: dict[str, Any] = {
            "last_action": action,
            "last_audit_id": audit_id,
            "updated_utc": timestamp_utc,
            "state": {
                "approve": "approved",
                "pause": "paused",
                "rollback": "rolled_back",
            }.get(action, action),
            "payload": body_data,
        }

        _atomic_append_audit_entry(audit_path, audit_entry)
        _atomic_write_json(lease_path, lease_state)

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "action": action,
                "audit_id": audit_id,
                "timestamp_utc": timestamp_utc,
                "lease_state": lease_state,
                "audit_log_path": str(audit_path),
            },
        )

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query_params = parse_qs(parsed.query)

        if path in MUTATION_ACTION_PATHS:
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {"ok": False, "error": "Method Not Allowed: use POST for cockpit mutations"},
            )
            return

        if path.startswith("/api/"):
            required_cap = "sse" if path in {"/api/stream", "/api/multi-repo/stream"} else "read"
            decision = self._authorize_capability(query_params, required_cap)
            if not decision.allowed:
                self._send_json(
                    decision.status_code,
                    {
                        "ok": False,
                        "error": decision.error_code,
                        "message": decision.message,
                    },
                )
                return
            if path in {"/api/live-feed", "/api/events"}:
                since_raw = (query_params.get("since_seq") or [None])[0]
                since_seq = _parse_non_negative_int(since_raw, default=0)
                self._send_json(
                    HTTPStatus.OK,
                    self.server.live_feed.poll_delta(since_seq=since_seq),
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
            if path == "/api/multi-repo":
                self._send_json(
                    HTTPStatus.OK,
                    collect_multi_repo_cockpit(include_prs=self.server.include_prs),
                )
                return
            if path == "/api/live-feed":
                since_raw = (query_params.get("since_seq") or [None])[0]
                since_seq = _parse_non_negative_int(since_raw, default=0)
                self._send_json(
                    HTTPStatus.OK,
                    self.server.live_feed.poll_delta(since_seq=since_seq),
                )
                return
            if path == "/api/multi-repo/stream":
                self._handle_multi_repo_sse_stream(query_params)
                return
            if path == "/api/stream":
                self._handle_sse_stream(query_params)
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
    workspace_roots: Sequence[Path | str] | None = None,
    token_registry: RBACTokenRegistry | None = None,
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
        workspace_roots=workspace_roots,
        token_registry=token_registry,
    )
    bound_host, bound_port = server.server_address[0], server.server_address[1]
    url_host = f"[{bound_host}]" if ":" in str(bound_host) else str(bound_host)
    url = f"http://{url_host}:{bound_port}/?token={session_token}"
    return server, url, session_token
