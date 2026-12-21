"""Pure-unit tests for fractalpus.cul.cdp_channel using a mock async transport."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from fractalpus.cul.cdp_channel import (
    CDPChannelManager,
    CDPCommand,
    TargetAllowlist,
)
from fractalpus.cul.errors import (
    BlockedOriginError,
    BridgeError,
    KillSwitchError,
    PermissionDeniedError,
)


class MockCDPTransport:
    """In-memory mock transport recording payloads and concurrency."""

    def __init__(self, delay: float = 0.0, error_on_method: str | None = None) -> None:
        self.delay = delay
        self.error_on_method = error_on_method
        self.received: list[dict[str, Any]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.received.append(payload)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay > 0:
                await asyncio.sleep(self.delay)
            if self.error_on_method and payload.get("method") == self.error_on_method:
                return {
                    "id": payload["id"],
                    "sessionId": payload["sessionId"],
                    "error": {"code": -32000, "message": "mock cdp error"},
                }
            return {
                "id": payload["id"],
                "sessionId": payload["sessionId"],
                "result": {"ok": True, "method": payload["method"]},
            }
        finally:
            self.in_flight -= 1


def _make_manager(
    transport: MockCDPTransport | None = None,
    allowed_origins: tuple[str, ...] = ("https://app.example.com", "https://docs.example.com"),
    allowed_target_ids: tuple[str, ...] | None = None,
    kill_switch=None,
) -> tuple[CDPChannelManager, MockCDPTransport]:
    mock = transport if transport is not None else MockCDPTransport()
    allowlist = TargetAllowlist(
        allowed_origins=allowed_origins,
        allowed_target_ids=allowed_target_ids,
    )
    mgr = CDPChannelManager(mock, allowlist, kill_switch=kill_switch)
    return mgr, mock


def test_concurrent_multi_tab_dispatch() -> None:
    transport = MockCDPTransport(delay=0.05)
    mgr, mock = _make_manager(transport=transport)
    mgr.register_tab("target-1", "session-1", "https://app.example.com/a")
    mgr.register_tab("target-2", "session-2", "https://docs.example.com/b")
    mgr.register_tab("target-3", "session-3", "https://app.example.com/c")

    commands = [
        CDPCommand("session-1", "DOM.getDocument", {"depth": 1}),
        CDPCommand("session-2", "Runtime.evaluate", {"expression": "1+1"}),
        CDPCommand("session-3", "Page.getLayoutMetrics"),
    ]
    results = asyncio.run(mgr.dispatch_batch(commands))

    assert len(results) == 3
    assert mock.max_in_flight == 3
    assert {r["sessionId"] for r in results} == {"session-1", "session-2", "session-3"}
    assert {p["id"] for p in mock.received} == {1, 2, 3}


def test_session_id_and_target_id_routing() -> None:
    mgr, mock = _make_manager()
    mgr.register_tab("t-alpha", "s-alpha", "https://app.example.com")
    mgr.register_tab("t-beta", "s-beta", "https://docs.example.com")

    res_direct = asyncio.run(mgr.send_command("s-alpha", "Page.captureScreenshot"))
    res_target = asyncio.run(mgr.send_to_target("t-beta", "DOM.getDocument", {"depth": 2}))

    assert res_direct["sessionId"] == "s-alpha"
    assert res_target["sessionId"] == "s-beta"
    assert mock.received[0]["sessionId"] == "s-alpha"
    assert mock.received[1]["sessionId"] == "s-beta"
    assert mock.received[1]["params"] == {"depth": 2}

    with pytest.raises(PermissionDeniedError):
        asyncio.run(mgr.send_command("s-unknown", "DOM.getDocument"))
    with pytest.raises(PermissionDeniedError):
        asyncio.run(mgr.send_to_target("t-unknown", "DOM.getDocument"))


def test_fail_closed_kill_switch_internal_and_external() -> None:
    mgr, mock = _make_manager()
    mgr.register_tab("t-1", "s-1", "https://app.example.com")
    mgr.engage_kill_switch("emergency halt")

    with pytest.raises(KillSwitchError, match="emergency halt"):
        asyncio.run(mgr.send_command("s-1", "DOM.getDocument"))
    with pytest.raises(KillSwitchError):
        mgr.register_tab("t-2", "s-2", "https://app.example.com")
    assert mock.received == []

    mgr.reset_kill_switch()
    res = asyncio.run(mgr.send_command("s-1", "DOM.getDocument"))
    assert res["result"]["ok"] is True

    # External predicate returning True halts dispatch
    ext_mgr, _ = _make_manager(kill_switch=lambda: True)
    with pytest.raises(KillSwitchError):
        ext_mgr.register_tab("t-1", "s-1", "https://app.example.com")

    # External predicate raising fails closed with KillSwitchError
    def _broken_switch() -> bool:
        raise RuntimeError("sensor offline")

    broken_mgr, _ = _make_manager(kill_switch=_broken_switch)
    with pytest.raises(KillSwitchError, match="failed closed"):
        broken_mgr.register_tab("t-1", "s-1", "https://app.example.com")


def test_target_allowlist_enforcement() -> None:
    # Empty allowlist is fail-closed
    empty_mgr = CDPChannelManager(MockCDPTransport())
    with pytest.raises(BlockedOriginError):
        empty_mgr.register_tab("t-1", "s-1", "https://app.example.com")

    # Disallowed origin rejected, allowed origin accepted
    mgr, _ = _make_manager(
        allowed_origins=("https://app.example.com",),
        allowed_target_ids=("t-allowed",),
    )
    with pytest.raises(BlockedOriginError):
        mgr.register_tab("t-allowed", "s-1", "https://evil.example.net")
    with pytest.raises(PermissionDeniedError):
        mgr.register_tab("t-denied", "s-2", "https://app.example.com")

    session = mgr.register_tab("t-allowed", "s-ok", "https://app.example.com/dashboard")
    assert session.origin == "https://app.example.com"
    assert mgr.list_tabs() == (session,)


def test_cdp_error_wrapped_in_bridge_error() -> None:
    transport = MockCDPTransport(error_on_method="Runtime.evaluate")
    mgr, _ = _make_manager(transport=transport)
    mgr.register_tab("t-1", "s-1", "https://app.example.com")

    with pytest.raises(BridgeError, match="mock cdp error"):
        asyncio.run(mgr.send_command("s-1", "Runtime.evaluate", {"expression": "bad"}))
