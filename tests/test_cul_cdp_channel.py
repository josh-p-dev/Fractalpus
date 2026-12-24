"""Pure-unit tests for fractalpus.cul.cdp_channel using a mock async transport."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul import cdp_channel
from fractalpus.cul.cdp_channel import (
    MAX_WS_FRAME_BYTES,
    CDPChannelManager,
    CDPCommand,
    TargetAllowlist,
    WebSocketCDPTransport,
    _register_browser_pid,
    _unregister_browser_pid,
    capture_rendered_page_cdp,
    probe_rendered_browser,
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


class _FakeWebSocket:
    """Controllable async fake WebSocket for testing WebSocketCDPTransport."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.inbox: asyncio.Queue[str | BaseException] = asyncio.Queue()
        self.closed = False

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> str:
        item = await self.inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def _install_fake_websockets(
    monkeypatch: pytest.MonkeyPatch,
    fake_ws: _FakeWebSocket,
    recorded_kwargs: dict[str, Any],
) -> None:
    async def _fake_connect(url: str, **kwargs: Any) -> _FakeWebSocket:
        recorded_kwargs["url"] = url
        recorded_kwargs.update(kwargs)
        return fake_ws

    ws_mod = types.ModuleType("websockets")
    ws_asyncio_mod = types.ModuleType("websockets.asyncio")
    ws_client_mod = types.ModuleType("websockets.asyncio.client")
    ws_client_mod.connect = _fake_connect  # type: ignore[attr-defined]
    ws_mod.connect = _fake_connect  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "websockets", ws_mod)
    monkeypatch.setitem(sys.modules, "websockets.asyncio", ws_asyncio_mod)
    monkeypatch.setitem(sys.modules, "websockets.asyncio.client", ws_client_mod)


def test_ws_transport_pipelined_out_of_order_and_events(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ws = _FakeWebSocket()
    connect_kwargs: dict[str, Any] = {}
    _install_fake_websockets(monkeypatch, fake_ws, connect_kwargs)
    events: list[dict[str, Any]] = []

    async def _run() -> None:
        async with WebSocketCDPTransport(
            "ws://127.0.0.1:9222/devtools/browser/test",
            command_timeout=2.0,
            event_handler=events.append,
        ) as transport:
            assert connect_kwargs["max_size"] == 16 * 1024 * 1024
            assert connect_kwargs["max_size"] == MAX_WS_FRAME_BYTES

            task1 = asyncio.create_task(transport.send({"id": 1, "method": "Slow.cmd"}))
            task2 = asyncio.create_task(transport.send({"id": 2, "method": "Fast.cmd"}))

            while len(fake_ws.sent) < 2:
                await asyncio.sleep(0.005)

            # Deliver unsolicited event and out-of-order responses (2 before 1).
            await fake_ws.inbox.put(json.dumps({"method": "Page.loadEventFired", "params": {"timestamp": 1.0}}))
            await fake_ws.inbox.put(json.dumps({"id": 2, "result": {"order": "second-sent-first-recv"}}))
            await fake_ws.inbox.put(json.dumps({"id": 1, "result": {"order": "first-sent-second-recv"}}))

            res2 = await task2
            res1 = await task1
            assert res2["result"]["order"] == "second-sent-first-recv"
            assert res1["result"]["order"] == "first-sent-second-recv"
            assert events == [{"method": "Page.loadEventFired", "params": {"timestamp": 1.0}}]
            assert transport._pending == {}

    asyncio.run(_run())


def test_ws_transport_timeout_and_close_clean_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ws = _FakeWebSocket()
    connect_kwargs: dict[str, Any] = {}
    _install_fake_websockets(monkeypatch, fake_ws, connect_kwargs)

    async def _run() -> None:
        transport = WebSocketCDPTransport(
            "ws://127.0.0.1:9222/devtools/browser/test",
            command_timeout=0.05,
        )
        await transport.connect()

        with pytest.raises(asyncio.TimeoutError):
            await transport.send({"id": 10, "method": "Never.replies"})
        assert 10 not in transport._pending

        pending_task = asyncio.create_task(transport.send({"id": 11, "method": "Still.pending"}))
        while not fake_ws.sent or fake_ws.sent[-1]["id"] != 11:
            await asyncio.sleep(0.005)

        await transport.close()
        with pytest.raises(BridgeError, match="closed"):
            await pending_task
        assert transport._pending == {}
        assert fake_ws.closed is True

    asyncio.run(_run())


def test_ws_transport_oversized_frame_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _PayloadTooBig(Exception):
        pass

    fake_ws = _FakeWebSocket()
    connect_kwargs: dict[str, Any] = {}
    _install_fake_websockets(monkeypatch, fake_ws, connect_kwargs)

    async def _run() -> None:
        transport = WebSocketCDPTransport(
            "ws://127.0.0.1:9222/devtools/browser/test",
            command_timeout=1.0,
        )
        await transport.connect()
        assert connect_kwargs["max_size"] == 16 * 1024 * 1024

        task = asyncio.create_task(transport.send({"id": 42, "method": "Page.captureScreenshot"}))
        while not fake_ws.sent:
            await asyncio.sleep(0.005)

        await fake_ws.inbox.put(_PayloadTooBig("message too big: exceeds limit"))
        with pytest.raises(BridgeError, match="MAX_WS_FRAME_BYTES"):
            await task
        assert transport._pending == {}
        await transport.close()

    asyncio.run(_run())


def test_close_tab_and_unregister_tab_send_close_target_and_log_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _CloseTargetMockTransport:
        def __init__(self, fail: bool = False) -> None:
            self.received: list[dict[str, Any]] = []
            self.fail = fail

        async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
            self.received.append(payload)
            if self.fail:
                raise RuntimeError("socket gone")
            return {"id": payload["id"], "result": {"success": True}}

    async def _run() -> None:
        ok_transport = _CloseTargetMockTransport(fail=False)
        mgr = CDPChannelManager(ok_transport, TargetAllowlist(allow_all_origins=True))
        mgr.register_tab("t-1", "s-1", "http://127.0.0.1:8000")
        mgr.register_tab("t-2", "s-2", "http://127.0.0.1:8000")

        removed1 = await mgr.close_tab("s-1", timeout=2.0)
        assert removed1 is not None and removed1.target_id == "t-1"
        assert ok_transport.received[0]["method"] == "Target.closeTarget"
        assert ok_transport.received[0]["params"] == {"targetId": "t-1"}

        removed2 = mgr.unregister_tab("s-2")
        assert removed2 is not None and removed2.target_id == "t-2"
        if mgr._close_tasks:
            await asyncio.gather(*list(mgr._close_tasks))
        assert ok_transport.received[1]["method"] == "Target.closeTarget"
        assert ok_transport.received[1]["params"] == {"targetId": "t-2"}

        fail_transport = _CloseTargetMockTransport(fail=True)
        fail_mgr = CDPChannelManager(fail_transport, TargetAllowlist(allow_all_origins=True))
        fail_mgr.register_tab("t-err", "s-err", "http://127.0.0.1:8000")
        with caplog.at_level(logging.WARNING):
            await fail_mgr.close_tab("s-err", timeout=2.0)
        assert any("t-err" in rec.message and "s-err" in rec.message for rec in caplog.records)

    asyncio.run(_run())


def test_pid_registry_atomic_register_and_unregister(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    reg_path = tmp_path / "ops" / "browser_farm_pids.json"
    monkeypatch.setenv("FRACTALPUS_BROWSER_PID_REGISTRY", str(reg_path))

    _register_browser_pid(999991, executable="fake-chrome")
    assert reg_path.is_file()
    data = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "999991" in data
    assert data["999991"]["executable"] == "fake-chrome"

    _unregister_browser_pid(999991)
    data_after = json.loads(reg_path.read_text(encoding="utf-8"))
    assert "999991" not in data_after


def test_rescued_exports_and_loopback_validation() -> None:
    assert "MAX_WS_FRAME_BYTES" in cdp_channel.__all__
    assert "probe_rendered_browser" in cdp_channel.__all__
    assert "capture_rendered_page_cdp" in cdp_channel.__all__
    assert MAX_WS_FRAME_BYTES == 16 * 1024 * 1024

    available, backend = probe_rendered_browser()
    assert isinstance(available, bool)
    assert isinstance(backend, str) and backend

    with pytest.raises(BlockedOriginError):
        capture_rendered_page_cdp("https://example.com/secret")
    with pytest.raises(BlockedOriginError):
        cdp_channel._validate_loopback_http_url("file:///etc/passwd")
