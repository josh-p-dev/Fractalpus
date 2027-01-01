"""Real loopback HTTP tests for MCP 2025-03-26 negotiation and Streamable HTTP."""

from __future__ import annotations

import http.client
import json
from typing import Any

import pytest

from fractalpus.mcp_server.http_transport import (
    MCP_HTTP_PATH,
    SESSION_HEADER,
    MCPStreamableHTTPTransport,
)
from fractalpus.mcp_server.server import (
    MCP_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPServer,
)


def _post_json(
    transport: MCPStreamableHTTPTransport,
    payload: dict[str, Any],
    *,
    auth_token: str | None = None,
    origin: str | None = None,
    path: str = MCP_HTTP_PATH,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    conn = http.client.HTTPConnection(transport.host, transport.port, timeout=5)
    try:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if auth_token is not None:
            headers["Authorization"] = f"Bearer {auth_token}"
        if origin is not None:
            headers["Origin"] = origin
        body = json.dumps(payload).encode("utf-8")
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, json.loads(raw)
    finally:
        conn.close()


def test_bind_non_loopback_fails_closed() -> None:
    server = MCPServer()
    with pytest.raises(ValueError, match="non-loopback"):
        MCPStreamableHTTPTransport(server, host="0.0.0.0", port=0)


def test_protocol_version_negotiation_2025_and_2024_fallback() -> None:
    assert "2025-03-26" in SUPPORTED_PROTOCOL_VERSIONS
    assert "2024-11-05" in SUPPORTED_PROTOCOL_VERSIONS
    assert MCP_PROTOCOL_VERSION == "2025-03-26"

    server = MCPServer()
    with MCPStreamableHTTPTransport(server, port=0) as transport:
        status, headers, body = _post_json(
            transport,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26"},
            },
            auth_token=transport.auth_token,
        )
        assert status == 200
        assert headers[SESSION_HEADER.lower()] == transport.session_id
        assert body["result"]["protocolVersion"] == "2025-03-26"

        status, headers, body = _post_json(
            transport,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            },
            auth_token=transport.auth_token,
        )
        assert status == 200
        assert headers[SESSION_HEADER.lower()] == transport.session_id
        assert body["result"]["protocolVersion"] == "2024-11-05"


def test_missing_or_invalid_auth_returns_401() -> None:
    server = MCPServer()
    with MCPStreamableHTTPTransport(server, port=0) as transport:
        payload = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        status_missing, _, _ = _post_json(transport, payload, auth_token=None)
        assert status_missing == 401

        status_bad, _, _ = _post_json(transport, payload, auth_token="wrong-token")
        assert status_bad == 401


def test_disallowed_origin_returns_403() -> None:
    server = MCPServer()
    with MCPStreamableHTTPTransport(server, port=0) as transport:
        status, _, _ = _post_json(
            transport,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            auth_token=transport.auth_token,
            origin="https://evil.example",
        )
        assert status == 403


def test_allowed_origin_and_absent_origin_serve_tools_list() -> None:
    server = MCPServer()
    with MCPStreamableHTTPTransport(server, port=0) as transport:
        allowed_origin = f"http://127.0.0.1:{transport.port}"
        status, headers, body = _post_json(
            transport,
            {"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
            auth_token=transport.auth_token,
            origin=allowed_origin,
        )
        assert status == 200
        assert headers[SESSION_HEADER.lower()] == transport.session_id
        assert isinstance(body["result"]["tools"], list)

        # Absent Origin (non-browser CLI client) is allowed cleanly.
        status_cli, headers_cli, body_cli = _post_json(
            transport,
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
            auth_token=transport.auth_token,
            origin=None,
        )
        assert status_cli == 200
        assert headers_cli[SESSION_HEADER.lower()] == transport.session_id
        assert isinstance(body_cli["result"]["tools"], list)
