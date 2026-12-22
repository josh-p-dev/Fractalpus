"""Pure stdlib loopback HTTP/1.1 + SSE server for the Fractalpus Swarm Cockpit."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from fractalpus.cockpit.event_bus import format_sse_frame
from fractalpus.cockpit.static_ui import get_cockpit_bundle_gzip, render_cockpit_html

try:
    from fractalpus import polyglot_onboard
except ImportError:
    polyglot_onboard = None  # type: ignore[assignment]

MAX_HEADER_BYTES = 64 * 1024
MAX_HEADERS = 128
MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_READ_TIMEOUT_S = 15.0
DEFAULT_SSE_KEEPALIVE_S = 15.0

SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'self' 'unsafe-inline'; connect-src 'self'",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_ALLOWED_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "[::1]", "localhost"})
_ALLOWED_HEADER_HOSTS = frozenset({"127.0.0.1", "localhost"})
_IPV6_LOOPBACK_HOST_RE = re.compile(r"^\[::1\](?::(\d+))?$")
_PORT_DIGITS_RE = re.compile(r"^\d+$")

_ROUTE_METHODS: dict[str, tuple[str, ...]] = {
    "/": ("GET",),
    "/api/vitals": ("GET",),
    "/api/lanes": ("GET",),
    "/api/events": ("GET",),
    "/api/stream": ("GET",),
    "/api/anomalies": ("GET",),
    "/api/control/kill": ("POST",),
    "/api/control/throttle": ("POST",),
    "/api/control/rollback/preview": ("POST",),
    "/api/control/rollback/apply": ("POST",),
    "/api/control/directive": ("GET", "POST"),
    "/api/graph/impact": ("GET", "POST"),
    "/api/dag": ("GET",),
    "/api/pareto": ("GET",),
    "/api/merge-radar": ("GET",),
    "/api/onboard-preview": ("GET",),
}


def _header_get(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def _is_valid_port(port_str: str) -> bool:
    if not _PORT_DIGITS_RE.match(port_str):
        return False
    port = int(port_str)
    return 1 <= port <= 65535


def _validate_loopback_host_port(value: str) -> tuple[bool, str]:
    if not value:
        return False, "empty host"
    if any(ch.isspace() for ch in value):
        return False, "whitespace in host"
    if any(ch in value for ch in ("@", "/", "?", "#", "\\")):
        return False, "disallowed characters in host"

    if value.startswith("["):
        match = _IPV6_LOOPBACK_HOST_RE.match(value)
        if not match:
            return False, f"disallowed IPv6 host: {value!r}"
        port_str = match.group(1)
        if port_str is not None and not _is_valid_port(port_str):
            return False, f"invalid port in host: {value!r}"
        return True, "ok"

    parts = value.split(":")
    if len(parts) > 2:
        return False, f"malformed host: {value!r}"

    host_part = parts[0].lower()
    if host_part not in _ALLOWED_HEADER_HOSTS:
        return False, f"non-loopback host: {host_part!r}"

    if len(parts) == 2 and not _is_valid_port(parts[1]):
        return False, f"invalid port in host: {value!r}"

    return True, "ok"


def _validate_peer_ip(peer_ip: str) -> tuple[bool, str]:
    if not isinstance(peer_ip, str):
        return False, "peer_ip must be a string"
    cleaned = peer_ip.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False, "empty peer IP"
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False, f"invalid peer IP: {peer_ip!r}"

    is_ipv4_mapped_loopback = (
        isinstance(ip, ipaddress.IPv6Address)
        and ip.ipv4_mapped is not None
        and ip.ipv4_mapped.is_loopback
    )
    if ip.is_loopback or is_ipv4_mapped_loopback:
        return True, "ok"
    return False, f"non-loopback peer IP: {peer_ip!r}"


def validate_request_security(
    peer_ip: str,
    headers: dict[str, str],
    *,
    bound_port: int | None = None,
) -> tuple[bool, str]:
    """Validate that a request originates from loopback with safe Host/Origin headers.

    Proxy-forwarding headers (``X-Forwarded-For``, ``Forwarded``, ``X-Real-IP``)
    are intentionally ignored.
    """
    _ = bound_port  # reserved for future strict port pinning; optional port allowed.

    ok, reason = _validate_peer_ip(peer_ip)
    if not ok:
        return False, reason

    host_hdr = _header_get(headers, "Host")
    if host_hdr is None:
        return False, "missing Host header"
    ok, reason = _validate_loopback_host_port(host_hdr.strip())
    if not ok:
        return False, f"invalid Host header: {reason}"

    origin_hdr = _header_get(headers, "Origin")
    if origin_hdr is not None:
        origin = origin_hdr.strip()
        if not origin or origin.lower() == "null":
            return False, f"invalid Origin header: {origin_hdr!r}"
        if any(ch.isspace() for ch in origin):
            return False, "whitespace in Origin header"
        if "@" in origin or "?" in origin or "#" in origin:
            return False, "disallowed components in Origin header"
        parsed = urlsplit(origin)
        if parsed.scheme.lower() != "http":
            return False, f"disallowed Origin scheme: {parsed.scheme!r}"
        if parsed.username is not None or parsed.password is not None:
            return False, "userinfo not allowed in Origin header"
        if parsed.query or parsed.fragment:
            return False, "query/fragment not allowed in Origin header"
        if parsed.path not in ("", "/"):
            return False, f"disallowed Origin path: {parsed.path!r}"
        ok, reason = _validate_loopback_host_port(parsed.netloc)
        if not ok:
            return False, f"invalid Origin host: {reason}"

    return True, "ok"


def _apply_security_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if headers:
        merged.update(headers)
    merged.update(SECURITY_HEADERS)
    return merged


def _json_response(
    status: int,
    payload: Any,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = _apply_security_headers(extra_headers)
    headers["Content-Type"] = "application/json; charset=utf-8"
    return status, headers, body


def _accepts_gzip(accept_encoding: str | None) -> bool:
    if not accept_encoding:
        return False
    for part in accept_encoding.split(","):
        token = part.strip().lower()
        if token == "gzip" or token.startswith("gzip;"):
            if ";q=0" in token.replace(" ", ""):
                # Reject explicit q=0 / q=0.0 / q=0.000
                q_part = token.replace(" ", "").split(";q=", 1)[1].split(";", 1)[0]
                try:
                    if float(q_part) <= 0.0:
                        continue
                except ValueError:
                    continue
            return True
    return False


def _parse_json_object(body: bytes) -> dict[str, Any]:
    if not body or not body.strip():
        return {}
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def _reason_phrase(status: int) -> str:
    phrases = {
        200: "OK",
        400: "Bad Request",
        403: "Forbidden",
        404: "Not Found",
        405: "Method Not Allowed",
        409: "Conflict",
        413: "Payload Too Large",
        431: "Request Header Fields Too Large",
        500: "Internal Server Error",
        501: "Not Implemented",
    }
    return phrases.get(status, "OK")


def _normalize_ci_status(rollup: Any) -> str:
    if not isinstance(rollup, list) or not rollup:
        return "pending"
    conclusions = {
        str(item.get("conclusion") or item.get("status") or "").upper()
        for item in rollup
        if isinstance(item, dict)
    }
    if any(c in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR") for c in conclusions):
        return "failure"
    if any(c in ("IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED", "") for c in conclusions):
        return "pending"
    return "success"


class CockpitServer:
    """Asyncio loopback HTTP/1.1 + SSE server for the Fractalpus Swarm Cockpit."""

    def __init__(
        self,
        event_bus: Any,
        state_index: Any,
        controls: Any,
        anomaly_monitor: Any | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        sse_keepalive_s: float = DEFAULT_SSE_KEEPALIVE_S,
        read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
        merge_radar_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        raw_host = host.strip()
        if raw_host.lower() not in _ALLOWED_BIND_HOSTS:
            raise ValueError(
                f"CockpitServer must bind to a loopback host, got {host!r}"
            )
        self.event_bus = event_bus
        self.state_index = state_index
        self.controls = controls
        self.anomaly_monitor = anomaly_monitor
        self.host = raw_host
        self._bind_host = raw_host[1:-1] if raw_host.startswith("[") and raw_host.endswith("]") else raw_host
        self._requested_port = int(port)
        self._bound_port: int = 0
        self._sse_keepalive_s = max(0.05, float(sse_keepalive_s))
        self._read_timeout_s = max(0.1, float(read_timeout_s))
        self._server: asyncio.AbstractServer | None = None
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._merge_radar_provider = merge_radar_provider

    @property
    def port(self) -> int:
        if self._bound_port:
            return self._bound_port
        return self._requested_port

    async def start(self) -> tuple[str, int]:
        """Start listening on the configured loopback host and port."""
        if self._server is not None:
            return self.host, self.port
        self._server = await asyncio.start_server(
            self._handle_client_wrapper,
            self._bind_host,
            self._requested_port,
        )
        sockets = self._server.sockets
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])
        return self.host, self.port

    async def stop(self) -> None:
        """Stop accepting connections and cancel active client tasks."""
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass
        tasks = list(self._client_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._client_tasks.clear()
        self._bound_port = 0

    def _parse_last_event_id(
        self,
        headers: dict[str, str],
        query: dict[str, list[str]],
    ) -> int | None:
        raw = _header_get(headers, "Last-Event-ID")
        if raw is None or not raw.strip():
            q_vals = query.get("last_event_id")
            if q_vals:
                raw = q_vals[-1]
        if raw is None or not raw.strip():
            return None
        return int(raw.strip())

    def _build_ui_response(self, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        resp_headers = _apply_security_headers(
            {
                "Content-Type": "text/html; charset=utf-8",
                "Vary": "Accept-Encoding",
            }
        )
        if _accepts_gzip(_header_get(headers, "Accept-Encoding")):
            body = get_cockpit_bundle_gzip()
            resp_headers["Content-Encoding"] = "gzip"
            return 200, resp_headers, body
        html = render_cockpit_html()
        body = html if isinstance(html, bytes) else html.encode("utf-8")
        return 200, resp_headers, body

    def _dispatch_request(
        self,
        method: str,
        route: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if route == "/" and method == "GET":
            return self._build_ui_response(headers)

        if route == "/api/vitals" and method == "GET":
            return _json_response(200, self.state_index.get_vitals())

        if route == "/api/lanes" and method == "GET":
            level = query.get("level", [None])[-1]
            status = query.get("status", [None])[-1]
            if level == "":
                level = None
            if status == "":
                status = None
            lanes = self.state_index.get_lanes(level=level, status=status)
            return _json_response(200, lanes)

        if route == "/api/anomalies" and method == "GET":
            if self.anomaly_monitor is None:
                return _json_response(
                    200,
                    {
                        "status": {"enabled": False, "state": "disabled"},
                        "alerts": [],
                        "proposals": [],
                    },
                )
            return _json_response(
                200,
                {
                    "status": self.anomaly_monitor.get_status(),
                    "alerts": self.anomaly_monitor.list_alerts(limit=50),
                    "proposals": self.anomaly_monitor.list_proposals(),
                },
            )

        if route == "/api/control/kill" and method == "POST":
            try:
                data = _parse_json_object(body)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return _json_response(400, {"error": f"invalid JSON: {exc}"})
            if data.get("action") == "clear":
                return _json_response(200, self.controls.clear_kill())
            reason = str(data.get("reason") or "operator kill")
            actor = str(data.get("actor") or "operator")
            scope = str(data.get("scope") or "all")
            return _json_response(
                200,
                self.controls.trigger_kill(reason, actor=actor, scope=scope),
            )

        if route == "/api/control/throttle" and method == "POST":
            try:
                data = _parse_json_object(body)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return _json_response(400, {"error": f"invalid JSON: {exc}"})
            try:
                result = self.controls.set_throttle(
                    max_concurrency=data.get("max_concurrency"),
                    effort_level=data.get("effort_level"),
                    actor=str(data.get("actor") or "operator"),
                )
            except (ValueError, TypeError) as exc:
                return _json_response(400, {"error": str(exc)})
            return _json_response(200, result)

        if route == "/api/control/rollback/preview" and method == "POST":
            try:
                data = _parse_json_object(body)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return _json_response(400, {"error": f"invalid JSON: {exc}"})
            target = data.get("target_checkpoint")
            if not isinstance(target, str) or not target.strip():
                return _json_response(400, {"error": "target_checkpoint is required"})
            try:
                preview = self.controls.rollback_preview(target.strip())
            except KeyError as exc:
                return _json_response(404, {"error": f"unknown checkpoint: {exc}"})
            return _json_response(200, preview)

        if route == "/api/control/rollback/apply" and method == "POST":
            try:
                data = _parse_json_object(body)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return _json_response(400, {"error": f"invalid JSON: {exc}"})
            target = data.get("target_checkpoint")
            if not isinstance(target, str) or not target.strip():
                return _json_response(400, {"error": "target_checkpoint is required"})
            preview_token = data.get("preview_token")
            status_code, payload = self.controls.rollback_apply(
                target.strip(),
                preview_token=preview_token,
            )
            return _json_response(int(status_code), payload)

        if route == "/api/control/directive" and method == "GET":
            raw_limit = query.get("limit", ["100"])[-1]
            try:
                limit = int(raw_limit)
            except ValueError:
                return _json_response(400, {"error": f"invalid limit: {raw_limit!r}"})
            return _json_response(
                200,
                {"directives": self.controls.list_directives(limit=limit)},
            )

        if route == "/api/control/directive" and method == "POST":
            try:
                data = _parse_json_object(body)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return _json_response(400, {"error": f"invalid JSON: {exc}"})
            text = data.get("text")
            if not isinstance(text, str):
                return _json_response(400, {"error": "text is required"})
            try:
                directive = self.controls.append_directive(
                    text,
                    target_lane=str(data.get("target_lane") or "all"),
                    priority=str(data.get("priority") or "normal"),
                    actor=str(data.get("actor") or "operator"),
                )
            except (ValueError, TypeError) as exc:
                return _json_response(400, {"error": str(exc)})
            return _json_response(200, directive)

        if route == "/api/graph/impact" and method == "GET":
            root = query.get("root", [None])[-1]
            if root == "":
                root = None
            return _json_response(200, self.controls.compute_impact_graph(root=root))

        if route == "/api/graph/impact" and method == "POST":
            try:
                data = _parse_json_object(body)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                return _json_response(400, {"error": f"invalid JSON: {exc}"})
            edges = data.get("edges")
            root = data.get("root")
            try:
                graph = self.controls.compute_impact_graph(edges=edges, root=root)
            except (ValueError, TypeError) as exc:
                return _json_response(400, {"error": str(exc)})
            return _json_response(200, graph)

        if route == "/api/dag" and method == "GET":
            if hasattr(self.state_index, "get_dag"):
                return _json_response(200, self.state_index.get_dag())
            return _json_response(200, {"nodes": [], "edges": [], "layout": "sugiyama_v1"})

        if route == "/api/pareto" and method == "GET":
            if hasattr(self.state_index, "get_pareto"):
                return _json_response(200, self.state_index.get_pareto())
            return _json_response(200, {"points": [], "frontier": []})

        if route == "/api/merge-radar" and method == "GET":
            return _json_response(200, self._get_merge_radar())

        if route == "/api/onboard-preview" and method == "GET":
            repo = query.get("repo", [""])[-1].strip()
            if not repo or not Path(repo).is_dir():
                return _json_response(
                    400,
                    {"error": "repo query parameter must be an existing directory"},
                )
            po = polyglot_onboard
            if po is None:
                try:
                    import fractalpus.polyglot_onboard as _po
                    po = _po
                except ImportError:
                    return _json_response(
                        501,
                        {"error": "polyglot_onboard is not available"},
                    )
            return _json_response(200, po.preview_onboarding(Path(repo)))

        return _json_response(404, {"error": "not found"})

    def _get_merge_radar(self) -> dict[str, Any]:
        if self._merge_radar_provider is not None:
            try:
                return self._merge_radar_provider()
            except Exception:
                return {"prs": [], "source": "offline_fallback"}
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--json",
                    "number,title,state,isDraft,headRefName,baseRefName,statusCheckRollup,mergeable",
                ],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            if proc.returncode != 0:
                return {"prs": [], "source": "offline_fallback"}
            raw_prs = json.loads(proc.stdout or "[]")
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
            return {"prs": [], "source": "offline_fallback"}

        prs: list[dict[str, Any]] = []
        for pr in raw_prs if isinstance(raw_prs, list) else []:
            if not isinstance(pr, dict):
                continue
            head_ref = str(pr.get("headRefName") or "")
            base_ref = str(pr.get("baseRefName") or "")
            mergeable = str(pr.get("mergeable") or "UNKNOWN")
            rollup = pr.get("statusCheckRollup") or []
            ci_status = _normalize_ci_status(rollup)
            is_draft = bool(pr.get("isDraft", False))
            state = str(pr.get("state") or "OPEN").upper()
            prs.append(
                {
                    "number": pr.get("number"),
                    "title": str(pr.get("title") or ""),
                    "state": state,
                    "isDraft": is_draft,
                    "head_ref": head_ref,
                    "base_ref": base_ref,
                    "ci_status": ci_status,
                    "mergeable": mergeable,
                    "ready": ci_status == "success" and mergeable == "MERGEABLE",
                    "stack_parent": base_ref if base_ref not in ("main", "master", "") else None,
                }
            )
        return {"prs": prs, "source": "live"}

    async def handle_raw_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        peer_ip: str = "127.0.0.1",
    ) -> tuple[int, dict[str, str], bytes]:
        """Process a single request in-process without opening a socket."""
        req_headers = dict(headers or {})
        ok, reason = validate_request_security(
            peer_ip,
            req_headers,
            bound_port=self._bound_port or None,
        )
        if not ok:
            return _json_response(403, {"error": f"forbidden: {reason}"})

        method_upper = method.upper()
        parsed = urlsplit(path)
        route = parsed.path or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)

        allowed = _ROUTE_METHODS.get(route)
        if allowed is None:
            return _json_response(404, {"error": "not found"})
        if method_upper not in allowed:
            return _json_response(
                405,
                {"error": "method not allowed"},
                extra_headers={"Allow": ", ".join(allowed)},
            )

        if route in ("/api/events", "/api/stream") and method_upper == "GET":
            try:
                last_event_id = self._parse_last_event_id(req_headers, query)
            except ValueError:
                return _json_response(400, {"error": "invalid last_event_id"})
            sub = self.event_bus.subscribe(last_event_id=last_event_id)
            chunks: list[bytes] = []
            try:
                while True:
                    try:
                        frame = await sub.next_frame(timeout=0.0)
                    except asyncio.TimeoutError:
                        break
                    chunks.append(format_sse_frame(frame))
            finally:
                self.event_bus.unsubscribe(sub)
            sse_headers = _apply_security_headers(
                {"Content-Type": "text/event-stream; charset=utf-8"}
            )
            return 200, sse_headers, b"".join(chunks)

        try:
            return self._dispatch_request(method_upper, route, query, req_headers, body)
        except Exception:
            return _json_response(500, {"error": "internal server error"})

    async def _handle_client_wrapper(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._client_tasks.add(task)
        try:
            await self._handle_client(reader, writer)
        finally:
            if task is not None:
                self._client_tasks.discard(task)

    async def _write_http_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        headers: dict[str, str],
        body: bytes,
    ) -> None:
        final_headers = _apply_security_headers(headers)
        final_headers["Content-Length"] = str(len(body))
        final_headers["Connection"] = "close"
        lines = [f"HTTP/1.1 {status} {_reason_phrase(status)}"]
        for key, value in final_headers.items():
            lines.append(f"{key}: {value}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        writer.write(head)
        if body:
            writer.write(body)
        await writer.drain()

    async def _stream_sse(
        self,
        writer: asyncio.StreamWriter,
        last_event_id: int | None,
    ) -> None:
        sse_headers = _apply_security_headers(
            {
                "Content-Type": "text/event-stream; charset=utf-8",
                "Connection": "close",
                "X-Accel-Buffering": "no",
            }
        )
        lines = ["HTTP/1.1 200 OK"]
        for key, value in sse_headers.items():
            lines.append(f"{key}: {value}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        writer.write(head)
        await writer.drain()

        sub = self.event_bus.subscribe(last_event_id=last_event_id)
        try:
            while True:
                try:
                    frame = await sub.next_frame(timeout=self._sse_keepalive_s)
                    payload = format_sse_frame(frame)
                except asyncio.TimeoutError:
                    payload = b": keepalive\n\n"
                writer.write(payload)
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError, BrokenPipeError, OSError):
            pass
        finally:
            self.event_bus.unsubscribe(sub)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            peername = writer.get_extra_info("peername")
            peer_ip = str(peername[0]) if peername else ""

            try:
                raw_head = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"),
                    timeout=self._read_timeout_s,
                )
            except asyncio.LimitOverrunError:
                status, headers, body = _json_response(431, {"error": "headers too large"})
                await self._write_http_response(writer, status, headers, body)
                return
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError):
                return

            if len(raw_head) > MAX_HEADER_BYTES:
                status, headers, body = _json_response(431, {"error": "headers too large"})
                await self._write_http_response(writer, status, headers, body)
                return

            head_text = raw_head[:-4].decode("latin-1")
            lines = head_text.split("\r\n")
            if not lines:
                status, headers, body = _json_response(400, {"error": "empty request"})
                await self._write_http_response(writer, status, headers, body)
                return

            req_parts = lines[0].split()
            if len(req_parts) != 3 or not req_parts[2].startswith("HTTP/1."):
                status, headers, body = _json_response(400, {"error": "malformed request line"})
                await self._write_http_response(writer, status, headers, body)
                return
            method, target, _version = req_parts

            if len(lines) - 1 > MAX_HEADERS:
                status, headers, body = _json_response(431, {"error": "too many headers"})
                await self._write_http_response(writer, status, headers, body)
                return

            req_headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" not in line:
                    status, headers, body = _json_response(400, {"error": "malformed header"})
                    await self._write_http_response(writer, status, headers, body)
                    return
                key, value = line.split(":", 1)
                req_headers[key.strip()] = value.strip()

            ok, reason = validate_request_security(
                peer_ip,
                req_headers,
                bound_port=self._bound_port or None,
            )
            if not ok:
                status, headers, body = _json_response(403, {"error": f"forbidden: {reason}"})
                await self._write_http_response(writer, status, headers, body)
                return

            content_length_hdr = _header_get(req_headers, "Content-Length")
            body_bytes = b""
            if content_length_hdr is not None:
                try:
                    content_length = int(content_length_hdr.strip())
                except ValueError:
                    status, headers, body = _json_response(400, {"error": "invalid Content-Length"})
                    await self._write_http_response(writer, status, headers, body)
                    return
                if content_length < 0:
                    status, headers, body = _json_response(400, {"error": "negative Content-Length"})
                    await self._write_http_response(writer, status, headers, body)
                    return
                if content_length > MAX_BODY_BYTES:
                    status, headers, body = _json_response(413, {"error": "request body too large"})
                    await self._write_http_response(writer, status, headers, body)
                    return
                if content_length > 0:
                    try:
                        body_bytes = await asyncio.wait_for(
                            reader.readexactly(content_length),
                            timeout=self._read_timeout_s,
                        )
                    except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                        status, headers, body = _json_response(400, {"error": "incomplete request body"})
                        await self._write_http_response(writer, status, headers, body)
                        return

            method_upper = method.upper()
            parsed = urlsplit(target)
            route = parsed.path or "/"
            query = parse_qs(parsed.query, keep_blank_values=True)

            allowed = _ROUTE_METHODS.get(route)
            if allowed is None:
                status, headers, body = _json_response(404, {"error": "not found"})
                await self._write_http_response(writer, status, headers, body)
                return
            if method_upper not in allowed:
                status, headers, body = _json_response(
                    405,
                    {"error": "method not allowed"},
                    extra_headers={"Allow": ", ".join(allowed)},
                )
                await self._write_http_response(writer, status, headers, body)
                return

            if route in ("/api/events", "/api/stream") and method_upper == "GET":
                try:
                    last_event_id = self._parse_last_event_id(req_headers, query)
                except ValueError:
                    status, headers, body = _json_response(400, {"error": "invalid last_event_id"})
                    await self._write_http_response(writer, status, headers, body)
                    return
                await self._stream_sse(writer, last_event_id)
                return

            try:
                status, headers, body = self._dispatch_request(
                    method_upper,
                    route,
                    query,
                    req_headers,
                    body_bytes,
                )
            except Exception:
                status, headers, body = _json_response(500, {"error": "internal server error"})

            await self._write_http_response(writer, status, headers, body)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
