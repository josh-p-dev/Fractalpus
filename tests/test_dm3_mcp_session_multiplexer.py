"""Behavioral acceptance tests for DM-3 #8589 multi-session loopback MCP multiplexer."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.mcp_server import (
    MCPServer,
    MultiplexedMCPHTTPTransport,
    SessionMultiplexer,
)
from fractalpus.mcp_server.http_transport import SESSION_HEADER


class _ManualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _post_mcp(
    url: str,
    payload: dict[str, object],
    *,
    token: str | None = None,
    session_id: str | None = None,
    origin: str | None = None,
) -> tuple[int, dict[str, object], str | None]:
    body = json.dumps(payload).encode("utf-8")
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if session_id is not None:
        headers[SESSION_HEADER] = session_id
    if origin is not None:
        headers["Origin"] = origin
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return resp.status, parsed, resp.headers.get(SESSION_HEADER)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        parsed = json.loads(raw) if raw else {}
        return exc.code, parsed, exc.headers.get(SESSION_HEADER)


def _ping_payload(req_id: int) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": req_id, "method": "ping", "params": {}}


def test_non_loopback_bind_host_fails_closed() -> None:
    server = MCPServer()
    for bad_host in ("0.0.0.0", "203.0.113.10", "::"):
        with pytest.raises(ValueError, match="non-loopback"):
            MultiplexedMCPHTTPTransport(server, host=bad_host)


def test_disallowed_origin_returns_403() -> None:
    mux = SessionMultiplexer()
    sid, token = mux.create_session()
    with MultiplexedMCPHTTPTransport(MCPServer(), multiplexer=mux) as transport:
        status, body, _ = _post_mcp(
            transport.url,
            _ping_payload(1),
            token=token,
            session_id=sid,
            origin="https://evil.example",
        )
        assert status == 403
        assert "Origin" in str(body.get("error", ""))


def test_fifty_plus_concurrent_sessions_isolated_zero_bleed() -> None:
    session_count = 55
    mux = SessionMultiplexer()
    sessions: list[tuple[str, str]] = []
    for idx in range(session_count):
        sid, token = mux.create_session(context={"window_index": idx})
        mux.subscribe(sid, f"topic-{idx}")
        sessions.append((sid, token))

    with MultiplexedMCPHTTPTransport(MCPServer(), multiplexer=mux) as transport:
        def _run_one(item: tuple[int, tuple[str, str]]) -> tuple[int, str | None, int]:
            idx, (sid, token) = item
            status, body, resp_sid = _post_mcp(
                transport.url,
                _ping_payload(idx),
                token=token,
                session_id=sid,
            )
            assert body.get("id") == idx
            return status, resp_sid, idx

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(_run_one, enumerate(sessions)))

    assert len(results) == session_count
    seen_sids: set[str] = set()
    for status, resp_sid, idx in results:
        assert status == 200
        assert resp_sid is not None
        expected_sid = sessions[idx][0]
        assert resp_sid == expected_sid
        seen_sids.add(resp_sid)
        assert mux.get_context(expected_sid) == {"window_index": idx}
        assert mux.get_subscriptions(expected_sid) == frozenset({f"topic-{idx}"})
    assert len(seen_sids) == session_count


def test_revoking_session_a_rejects_only_session_a() -> None:
    mux = SessionMultiplexer()
    sid_a, tok_a = mux.create_session(context={"name": "A"})
    others = [mux.create_session(context={"name": f"S{i}"}) for i in range(5)]

    with MultiplexedMCPHTTPTransport(MCPServer(), multiplexer=mux) as transport:
        assert mux.revoke_session(sid_a) is True
        assert mux.revoke_session(sid_a) is False

        status_a, _, _ = _post_mcp(
            transport.url, _ping_payload(1), token=tok_a, session_id=sid_a
        )
        assert status_a == 401

        for idx, (sid, tok) in enumerate(others):
            status, _, resp_sid = _post_mcp(
                transport.url, _ping_payload(idx + 2), token=tok, session_id=sid
            )
            assert status == 200
            assert resp_sid == sid


def test_dual_key_grace_window_rotation_zero_dropped_requests() -> None:
    clock = _ManualClock()
    mux = SessionMultiplexer(clock=clock)
    sid, old_token = mux.create_session(context={"role": "ide-window"})

    with MultiplexedMCPHTTPTransport(MCPServer(), multiplexer=mux) as transport:
        new_token = mux.rotate_token(sid, grace_seconds=10.0)
        assert new_token != old_token

        # Immediately after rotation: both new and old tokens succeed.
        s_new, _, r_new = _post_mcp(
            transport.url, _ping_payload(1), token=new_token, session_id=sid
        )
        s_old, _, r_old = _post_mcp(
            transport.url, _ping_payload(2), token=old_token, session_id=sid
        )
        assert (s_new, r_new) == (200, sid)
        assert (s_old, r_old) == (200, sid)

        # Still inside grace window (t + 9.5s).
        clock.advance(9.5)
        s_grace, _, _ = _post_mcp(
            transport.url, _ping_payload(3), token=old_token, session_id=sid
        )
        assert s_grace == 200

        # After grace expiry (t + 10.5s): old rejected 401, new stays 200.
        clock.advance(1.0)
        s_expired, _, _ = _post_mcp(
            transport.url, _ping_payload(4), token=old_token, session_id=sid
        )
        s_after, _, _ = _post_mcp(
            transport.url, _ping_payload(5), token=new_token, session_id=sid
        )
        assert s_expired == 401
        assert s_after == 200


def test_session_id_mismatch_rejected_with_401() -> None:
    mux = SessionMultiplexer()
    sid_a, tok_a = mux.create_session()
    sid_b, _ = mux.create_session()

    with MultiplexedMCPHTTPTransport(MCPServer(), multiplexer=mux) as transport:
        status, _, _ = _post_mcp(
            transport.url, _ping_payload(1), token=tok_a, session_id=sid_b
        )
        assert status == 401
        status_ok, _, resp_sid = _post_mcp(
            transport.url, _ping_payload(2), token=tok_a, session_id=sid_a
        )
        assert status_ok == 200
        assert resp_sid == sid_a
