"""Tests for BH-16B (#9570): lazy-load http.server in MCP HTTP transports."""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.request

from fractalpus.mcp_server.http_transport import (
    SESSION_HEADER,
    MCPStreamableHTTPTransport,
)
from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.session_multiplexer import (
    MultiplexedMCPHTTPTransport,
    SessionMultiplexer,
)


def _post_json(url: str, payload: dict[str, object], headers: dict[str, str]) -> tuple[int, dict[str, object], dict[str, str]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            **headers,
        },
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        return resp.status, body, dict(resp.headers.items())


def test_importing_mcp_http_transports_does_not_load_http_server() -> None:
    code = (
        "import sys; "
        "import fractalpus.mcp_server.http_transport; "
        "assert 'http.server' not in sys.modules, 'http.server loaded by http_transport'; "
        "import fractalpus.mcp_server.session_multiplexer; "
        "assert 'http.server' not in sys.modules, 'http.server loaded by session_multiplexer'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_streamable_http_transport_roundtrip() -> None:
    server = MCPServer()
    transport = MCPStreamableHTTPTransport(server)
    with transport:
        status, body, headers = _post_json(
            transport.url,
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"Authorization": f"Bearer {transport.auth_token}"},
        )
        assert status == 200
        assert body["id"] == 1
        assert headers.get(SESSION_HEADER) == transport.session_id


def test_multiplexed_http_transport_roundtrip() -> None:
    server = MCPServer()
    mux = SessionMultiplexer()
    session_id, token = mux.create_session(context={"role": "test"})
    transport = MultiplexedMCPHTTPTransport(server, multiplexer=mux)
    with transport:
        status, body, headers = _post_json(
            transport.url,
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {
                "Authorization": f"Bearer {token}",
                SESSION_HEADER: session_id,
            },
        )
        assert status == 200
        assert body["id"] == 2
        assert headers.get(SESSION_HEADER) == session_id
