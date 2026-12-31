"""Behavioral contract tests for the unified BrowserExecutor and thin CUL shims."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from fractalpus.ghost_hands.browser_executor import (
    AIMDBackoffController,
    BLOCKED_SSRF_MARKER,
    BloodBrowserTransport,
    BrowserExecutor,
    BrowserExecutorConfig,
    BrowserTask,
    CDPLiveTransport,
    DynamicConcurrencyGovernor,
    IMMUTABLE_HARD_WALLS,
    LoopbackHttpTransport,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_FAILED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    check_kill_switch,
    detect_immutable_wall,
    is_kill_switch_engaged,
    parse_retry_after,
    validate_navigation_url,
)
from fractalpus.ghost_hands.errors import KillSwitchError
from fractalpus.ghost_hands.tier_policy import (
    ActionTier,
    PolicyDecision,
    SignedLoopbackGrant,
    SsrfBlockedError,
    is_fenced_web_content,
)


class _LoopbackTestServer:
    """Real local ThreadingHTTPServer for behavioral browser executor tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.hits: dict[str, int] = {}
        self.post_payloads: list[str] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> _LoopbackTestServer:
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _record(self) -> int:
                with parent._lock:
                    count = parent.hits.get(self.path, 0) + 1
                    parent.hits[self.path] = count
                    return count

            def _send_html(self, status: int, body: str, extra_headers: dict[str, str] | None = None) -> None:
                raw = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                if extra_headers:
                    for key, val in extra_headers.items():
                        self.send_header(key, val)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                count = self._record()
                time.sleep(0.02)

                if self.path.startswith("/rate-limited") and count == 1:
                    self._send_html(
                        429,
                        "<html><head><title>Too Many Requests</title></head><body>Slow down</body></html>",
                        {"Retry-After": "0.1"},
                    )
                    return

                if self.path.startswith("/wall/captcha"):
                    self._send_html(
                        200,
                        "<html><head><title>Security Check</title></head>"
                        "<body><h1>Verify you are human</h1><div class='g-recaptcha'></div></body></html>",
                    )
                    return

                if self.path.startswith("/wall/mfa"):
                    self._send_html(
                        401,
                        "<html><head><title>Sign in</title></head><body>Please enter your MFA code</body></html>",
                    )
                    return

                if self.path.startswith("/wall/kyc"):
                    self._send_html(
                        200,
                        "<html><head><title>KYC</title></head>"
                        "<body>Complete identity verification and upload government ID</body></html>",
                    )
                    return

                if self.path.startswith("/wall/payment"):
                    self._send_html(
                        200,
                        "<html><head><title>Checkout</title></head>"
                        "<body>Confirm payment and authorize credit card charge</body></html>",
                    )
                    return

                if self.path.startswith("/wall/keystore"):
                    self._send_html(
                        200,
                        "<html><head><title>Wallet</title></head>"
                        "<body>Export private key or enter your seed phrase</body></html>",
                    )
                    return

                self._send_html(
                    200,
                    f"<html><head><title>Tab {self.path}</title></head>"
                    f"<body><main>Payload for {self.path} hit={count}</main></body></html>",
                )

            def do_POST(self) -> None:
                self._record()
                length = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
                with parent._lock:
                    parent.post_payloads.append(data)
                self._send_html(
                    200,
                    f"<html><head><title>Action OK</title></head><body>Clicked {self.path}</body></html>",
                )

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        host, port = self._server.server_address
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


def _make_loopback_executor(ops_dir: Path, port: int | None = None, *, max_retries: int = 2) -> BrowserExecutor:
    grant = SignedLoopbackGrant.mint("127.0.0.1", port) if port is not None else None
    cfg = BrowserExecutorConfig(
        ops_dir=ops_dir,
        allow_loopback=True,
        loopback_grant=grant,
        max_retries=max_retries,
        base_backoff_seconds=0.05,
        max_backoff_seconds=1.0,
    )
    return BrowserExecutor(transport=LoopbackHttpTransport(loopback_grant=grant), config=cfg)


def _server_port(server: _LoopbackTestServer) -> int:
    assert server._server is not None
    return int(server._server.server_address[1])


def test_multi_tab_extract_and_action_are_fenced(tmp_path: Path) -> None:
    with _LoopbackTestServer() as server:
        port = _server_port(server)
        ops_dir = tmp_path / ".ops"
        tasks = [
            BrowserTask(url=f"{server.base_url}/page-{i}", task_id=f"tab-{i}", action="extract")
            for i in range(6)
        ]
        tasks.append(
            BrowserTask(
                url=f"{server.base_url}/submit",
                task_id="tab-click",
                action="click",
                selector="#go",
            )
        )

        async def _run_all():
            return await asyncio.gather(
                *(_make_loopback_executor(ops_dir, port).execute_task(t) for t in tasks)
            )

        results = asyncio.run(_run_all())
        assert {r.task_id for r in results} == {t.task_id for t in tasks}
        extract_results = [r for r in results if r.task_id != "tab-click"]
        click_result = next(r for r in results if r.task_id == "tab-click")
        assert {r.task_id for r in extract_results} == {
            t.task_id for t in tasks if t.action == "extract"
        }
        for res in extract_results:
            assert res.status == TAB_STATUS_COMPLETED
            assert res.status_code == 200
            assert res.wall is None
            assert is_fenced_web_content(res.fenced_content)
            assert "[UNTRUSTED_WEB_CONTENT" in res.fenced_content
            assert "[/UNTRUSTED_WEB_CONTENT]" in res.fenced_content
        assert any("Payload for /page-0" in r.content for r in extract_results)
        assert click_result.status == TAB_STATUS_FAILED
        assert "unsupported_action" in (click_result.error or "")


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1:8080/internal",
        "http://localhost:9222/json/list",
        "http://169.254.169.254/latest/meta-data/",
        "http://" + "10." + "0.0.1/admin",
        "http://" + "192." + "168.1.1/router",
        "file:///etc/passwd",
    ],
)
def test_ssrf_blocks_private_metadata_and_ungranted_loopback(blocked_url: str) -> None:
    with pytest.raises(SsrfBlockedError) as exc_info:
        validate_navigation_url(blocked_url, allow_loopback=False)
    assert BLOCKED_SSRF_MARKER in str(exc_info.value)


def test_kill_switch_fails_closed(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    assert not is_kill_switch_engaged(ops_dir)
    check_kill_switch(ops_dir)

    kill_file = ops_dir / "ghost_hands_kill_switch"
    kill_file.write_text("engaged", encoding="utf-8")
    assert is_kill_switch_engaged(ops_dir)

    with pytest.raises(KillSwitchError):
        check_kill_switch(ops_dir)

    with _LoopbackTestServer() as server:
        executor = _make_loopback_executor(ops_dir)
        with pytest.raises(KillSwitchError):
            asyncio.run(executor.execute_task(BrowserTask(url=f"{server.base_url}/ok", task_id="ks")))
        assert server.hits == {}


@pytest.mark.parametrize(
    ("path", "expected_wall"),
    [
        ("/wall/captcha", "captcha_or_turnstile"),
        ("/wall/mfa", "missing_login_or_mfa"),
        ("/wall/kyc", "kyc_identity_verification"),
        ("/wall/payment", "outbound_financial_spend"),
        ("/wall/keystore", "secret_keystore_or_private_key_access"),
    ],
)
def test_all_five_immutable_hard_walls_fail_closed(tmp_path: Path, path: str, expected_wall: str) -> None:
    assert expected_wall in IMMUTABLE_HARD_WALLS
    with _LoopbackTestServer() as server:
        executor = _make_loopback_executor(tmp_path / ".ops", _server_port(server))
        res = asyncio.run(
            executor.execute_task(BrowserTask(url=f"{server.base_url}{path}", task_id=f"wall-{expected_wall}"))
        )
        assert res.wall == expected_wall
        assert res.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF


@pytest.mark.parametrize("wall", sorted(IMMUTABLE_HARD_WALLS))
def test_detect_immutable_wall_honors_explicit_context_flag(wall: str) -> None:
    assert detect_immutable_wall("", context={"immutable_wall": wall}) == wall


def test_http_429_retry_after_backoff_and_recovery(tmp_path: Path) -> None:
    assert parse_retry_after("0.25") == pytest.approx(0.25)
    aimd = AIMDBackoffController(base_delay_seconds=0.1, max_delay_seconds=5.0)
    delay = aimd.record_rate_limit("http://127.0.0.1:9999", retry_after="0.2")
    assert delay >= 0.2
    aimd.record_success("http://127.0.0.1:9999")

    with _LoopbackTestServer() as server:
        executor = _make_loopback_executor(tmp_path / ".ops", _server_port(server), max_retries=2)
        res = asyncio.run(
            executor.execute_task(BrowserTask(url=f"{server.base_url}/rate-limited", task_id="rl-1"))
        )
        assert res.status == TAB_STATUS_COMPLETED
        assert res.status_code == 200
        assert res.attempts >= 2
        assert server.hits["/rate-limited"] == 2
        assert res.retry_after_slept_s >= 0.05


def test_dynamic_concurrency_governor_scales_above_one_tab() -> None:
    governor = DynamicConcurrencyGovernor(per_tab_ram_mb=32.0)
    concurrency = governor.compute_concurrency(pending_tasks=12)
    assert concurrency > 1


def test_public_import_compatibility_smoke() -> None:
    from fractalpus.ghost_hands import (
        blood_browser_adapter,
        browser_farm_v2,
        cdp_channel,
        dogfood_browser_swarm,
        real_browser_bridge,
        web_swarm,
    )

    assert callable(browser_farm_v2.parse_retry_after)
    assert browser_farm_v2.parse_retry_after("2.0") == pytest.approx(2.0)
    assert callable(real_browser_bridge.default_swarm_profile_dir)
    assert isinstance(real_browser_bridge.default_swarm_profile_dir(), Path)
    assert callable(cdp_channel.is_cdp_method_denied)
    assert isinstance(cdp_channel.is_cdp_method_denied("Page.navigate"), bool)
    assert hasattr(web_swarm, "WebSwarmOrchestrator")
    assert hasattr(blood_browser_adapter, "BloodBrowserSwarmAdapter")
    assert callable(dogfood_browser_swarm.run_browser_dogfood_gauntlet)


def test_emit_ghost_hands_decision_effect_alias_and_export() -> None:
    from fractalpus.ghost_hands import browser_executor
    from fractalpus.ghost_hands.browser_executor import (
        _emit_ghost_hands_decision_effect,
        emit_ghost_hands_decision_effect,
    )

    assert emit_ghost_hands_decision_effect is _emit_ghost_hands_decision_effect
    assert "emit_ghost_hands_decision_effect" in browser_executor.__all__


def test_emit_ghost_hands_decision_effect_effective_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.ghost_hands.browser_executor import _emit_ghost_hands_decision_effect
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    captured: list[tuple[str, dict[str, Any]]] = []

    def _fake_record(organ_id: str, **kwargs: Any) -> dict[str, Any]:
        captured.append((organ_id, kwargs))
        return {"id": "rec-1"}

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _fake_record)

    ops_dir = tmp_path / ".ops"
    result = _emit_ghost_hands_decision_effect(
        "fractalpus.ghost_hands.browser_executor",
        action="test_action",
        consumer_id="test_consumer",
        activation_mechanism="direct",
        before="a",
        after="b",
        receipt_id="rcpt-1",
        effective=True,
        crash_count=0,
        ops_dir=ops_dir,
        detail={"k": "v"},
    )

    assert result == {"id": "rec-1"}
    assert len(captured) == 1
    organ_id, call = captured[0]
    assert organ_id == "fractalpus.ghost_hands.browser_executor"
    assert call["phase"] == "ghost_hands:test_action"
    assert call["invoked"] is True
    assert call["effective"] is True
    assert call["detail"] == {"action": "test_action", "k": "v"}
    contract = call["decision_contract"]
    effect = call["decision_effect"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"] == "fractalpus.ghost_hands.browser_executor"
    assert contract["identified_consumer"] == "test_consumer"
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["claimed_state"] == "EFFECTIVE"
    assert effect["behavioral_delta"]["changed"] is True
    assert effect["behavioral_delta"]["before"] == "a"
    assert effect["behavioral_delta"]["after"] == "b"
    assert effect["behavioral_delta"]["receipt_id"] == "rcpt-1"


def test_emit_ghost_hands_decision_effect_invoked_and_crash_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.ghost_hands.browser_executor import emit_ghost_hands_decision_effect
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    captured: list[tuple[str, dict[str, Any]]] = []

    def _fake_record(organ_id: str, **kwargs: Any) -> dict[str, Any]:
        captured.append((organ_id, kwargs))
        return {"id": "rec-2"}

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _fake_record)

    emit_ghost_hands_decision_effect(
        "fractalpus.ghost_hands.browser_executor",
        action="test_action",
        consumer_id="test_consumer",
        activation_mechanism="direct",
        before="a",
        after="a",
        receipt_id="rcpt-2",
        effective=False,
        crash_count=1,
        ops_dir=tmp_path / ".ops",
    )

    assert len(captured) == 1
    _, call = captured[0]
    effect = call["decision_effect"]
    assert effect["claimed_state"] == "INVOKED"
    assert effect["behavioral_delta"]["changed"] is False
    assert effect["crash_count"] == 1


def test_emit_ghost_hands_decision_effect_fail_safe_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.ghost_hands.browser_executor import _emit_ghost_hands_decision_effect
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _boom)

    result = _emit_ghost_hands_decision_effect(
        "fractalpus.ghost_hands.browser_executor",
        action="test_action",
        consumer_id="test_consumer",
        activation_mechanism="direct",
        before="a",
        after="b",
        receipt_id="rcpt-3",
        effective=True,
        crash_count=0,
        ops_dir=tmp_path / ".ops",
    )

    assert result is None


def test_finding1_cdp_live_transport_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect
    from fractalpus.ghost_hands import cdp_channel, real_browser_bridge

    assert CDPLiveTransport().mode == "auto"
    assert CDPLiveTransport(mode="auto_dual").mode == "auto"

    sig = inspect.signature(real_browser_bridge.acquire_real_browser)
    assert "mode" in sig.parameters
    mode_param = sig.parameters["mode"]
    assert "auto_dual" not in str(mode_param.annotation)

    calls: list[tuple[str, Any]] = []

    class _FakeSession:
        browser_ws_url = "ws://127.0.0.1:9222/devtools/browser/fake"

        def close(self) -> None:
            calls.append(("session.close", None))

    class _FakeTab:
        session_id = "sess-1"

    class _FakeWsTransport:
        def __init__(self, ws_url: str) -> None:
            calls.append(("ws.init", ws_url))

        async def connect(self) -> None:
            calls.append(("ws.connect", None))

        async def close(self) -> None:
            calls.append(("ws.close", None))

    class _FakeChannelManager:
        def __init__(self, transport: Any) -> None:
            calls.append(("mgr.init", type(transport).__name__))

        async def create_tab(self, url: str = "about:blank", timeout: float = 30.0) -> _FakeTab:
            calls.append(("create_tab", url))
            return _FakeTab()

        async def navigate(self, session_id: str, url: str, timeout: float = 30.0) -> dict[str, Any]:
            calls.append(("navigate", (session_id, url)))
            return {"result": {}}

        async def evaluate(
            self, session_id: str, expression: str, *, return_by_value: bool = True, timeout: float = 30.0
        ) -> Any:
            calls.append(("evaluate", expression))
            if "outerHTML" in expression:
                return "<html><head><title>CDP</title></head><body>Hello CDP</body></html>"
            if expression == "location.href":
                return "https://example.com/final"
            if "responseStatus" in expression:
                return None
            return None

        async def close_tab(self, session_id: str) -> None:
            calls.append(("close_tab", session_id))

    monkeypatch.setattr(real_browser_bridge, "acquire_real_browser", lambda mode="auto": _FakeSession())
    monkeypatch.setattr(cdp_channel, "WebSocketCDPTransport", _FakeWsTransport)
    monkeypatch.setattr(cdp_channel, "CDPChannelManager", _FakeChannelManager)

    async def _run() -> dict[str, Any]:
        t = CDPLiveTransport(mode="auto_dual")
        try:
            return await t.fetch("https://example.com/page")
        finally:
            await t.close()

    res = asyncio.run(_run())
    assert res["status_code"] is None
    assert res["url"] == "https://example.com/final"
    assert "Hello CDP" in res["body"]
    call_names = [name for name, _ in calls]
    assert "create_tab" in call_names
    assert "navigate" in call_names
    assert "evaluate" in call_names
    assert "close_tab" in call_names
    assert "open_tab" not in call_names


def test_finding2_action_safety_transports(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.ghost_hands import cdp_channel, real_browser_bridge

    with _LoopbackTestServer() as server:
        t = LoopbackHttpTransport(loopback_grant=SignedLoopbackGrant.mint("127.0.0.1", _server_port(server)))
        res = asyncio.run(t.action(f"{server.base_url}/submit", action="click", selector="#go"))
        assert "unsupported_action" in (res.get("error") or "")
        assert "action_executed" not in res
        assert server.hits == {}

    adapter_called = {"count": 0}

    class _FakeAdapter:
        def fetch(self, *args: Any, **kwargs: Any) -> Any:
            adapter_called["count"] += 1
            raise AssertionError("adapter.fetch must not be called for action()")

    bb = BloodBrowserTransport(adapter=_FakeAdapter())
    bb_res = asyncio.run(bb.action("https://example.com/submit", action="click", selector="#go"))
    assert "unsupported_action" in (bb_res.get("error") or "")
    assert adapter_called["count"] == 0

    eval_calls: list[str] = []

    class _FakeSession:
        browser_ws_url = "ws://127.0.0.1:9222/devtools/browser/fake"

    class _FakeTab:
        session_id = "sess-act"

    class _FakeWsTransport:
        def __init__(self, ws_url: str) -> None:
            pass

        async def connect(self) -> None:
            pass

        async def close(self) -> None:
            pass

    class _FakeChannelManager:
        def __init__(self, transport: Any) -> None:
            pass

        async def create_tab(self, url: str = "about:blank", timeout: float = 30.0) -> _FakeTab:
            return _FakeTab()

        async def navigate(self, session_id: str, url: str, timeout: float = 30.0) -> dict[str, Any]:
            return {"result": {"status": 200}}

        async def evaluate(
            self, session_id: str, expression: str, *, return_by_value: bool = True, timeout: float = 30.0
        ) -> Any:
            eval_calls.append(expression)
            if ".click()" in expression:
                return True
            if "outerHTML" in expression:
                return "<html><body>Clicked</body></html>"
            if expression == "location.href":
                return "https://example.com/after"
            return None

        async def close_tab(self, session_id: str) -> None:
            pass

    monkeypatch.setattr(real_browser_bridge, "acquire_real_browser", lambda mode="auto": _FakeSession())
    monkeypatch.setattr(cdp_channel, "WebSocketCDPTransport", _FakeWsTransport)
    monkeypatch.setattr(cdp_channel, "CDPChannelManager", _FakeChannelManager)

    cdp = CDPLiveTransport()
    click_res = asyncio.run(cdp.action("https://example.com/form", action="click", selector="#submit"))
    assert click_res["action_executed"] == "click"
    assert click_res["selector"] == "#submit"
    assert any("#submit" in expr and ".click()" in expr for expr in eval_calls)

    bad_res = asyncio.run(cdp.action("https://example.com/form", action="drag_and_drop", selector="#a"))
    assert "unsupported_action" in (bad_res.get("error") or "")


def test_finding3_policy_and_authority_enforced_before_dispatch(tmp_path: Path) -> None:
    dispatches = {"count": 0}

    class _CountingTransport:
        name = "counting"

        async def fetch(self, url: str, **kwargs: Any) -> dict[str, Any]:
            dispatches["count"] += 1
            return {"url": url, "status_code": 200, "headers": {}, "body": "ok"}

        async def action(self, url: str, **kwargs: Any) -> dict[str, Any]:
            dispatches["count"] += 1
            return {"url": url, "status_code": 200, "headers": {}, "body": "ok"}

        async def close(self) -> None:
            return None

    class _FakePolicy:
        def __init__(self, decision: PolicyDecision) -> None:
            self._decision = decision

        def evaluate(self, *args: Any, **kwargs: Any) -> PolicyDecision:
            return self._decision

    ops_dir = tmp_path / ".ops"
    cfg = BrowserExecutorConfig(ops_dir=ops_dir)
    task = BrowserTask(url="https://example.com/page", task_id="t1")

    ks_policy = _FakePolicy(
        PolicyDecision(
            action="extract",
            allowed=False,
            tier=ActionTier.BLOCKED,
            rule_id="kill_switch",
            reason="kill switch active",
            requires_human_handoff=True,
            kill_switch_engaged=True,
        )
    )
    with pytest.raises(KillSwitchError):
        asyncio.run(BrowserExecutor(transport=_CountingTransport(), config=cfg, policy=ks_policy).execute_task(task))
    assert dispatches["count"] == 0

    handoff_policy = _FakePolicy(
        PolicyDecision(
            action="extract",
            allowed=False,
            tier=ActionTier.TIER_B_HUMAN_CONFIRM,
            rule_id="human_gate",
            reason="needs approval",
            requires_human_handoff=True,
            kill_switch_engaged=False,
        )
    )
    ho_res = asyncio.run(
        BrowserExecutor(transport=_CountingTransport(), config=cfg, policy=handoff_policy).execute_task(task)
    )
    assert ho_res.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
    assert ho_res.wall == "human_gate"
    assert dispatches["count"] == 0

    deny_policy = _FakePolicy(
        PolicyDecision(
            action="extract",
            allowed=False,
            tier=ActionTier.BLOCKED,
            rule_id="policy_deny",
            reason="blocked by policy",
            requires_human_handoff=False,
            kill_switch_engaged=False,
        )
    )
    deny_res = asyncio.run(
        BrowserExecutor(transport=_CountingTransport(), config=cfg, policy=deny_policy).execute_task(task)
    )
    assert deny_res.status == TAB_STATUS_FAILED
    assert "blocked by policy" in (deny_res.error or "")
    assert dispatches["count"] == 0

    class _FakeHWResult:
        blocked = True
        wall_id = "outbound_financial_spend"
        reason = "financial spend blocked"

    class _FakeAuthority:
        def check_immutable_hard_walls(self, *args: Any, **kwargs: Any) -> _FakeHWResult:
            return _FakeHWResult()

    auth_res = asyncio.run(
        BrowserExecutor(
            transport=_CountingTransport(),
            config=cfg,
            authority=_FakeAuthority(),
        ).execute_task(task)
    )
    assert auth_res.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
    assert auth_res.wall == "outbound_financial_spend"
    assert dispatches["count"] == 0


def test_finding4_blood_browser_fetch_result_contract(tmp_path: Path) -> None:
    from fractalpus.ghost_hands.blood_browser_adapter import BloodBrowserFetchResult

    ok_result = BloodBrowserFetchResult(
        url="https://example.com/bb",
        title="BB",
        html="<html><head><title>BB</title></head><body>Extracted</body></html>",
        markdown="Extracted",
        final_url="https://example.com/bb",
        status_code=200,
        ok=True,
        requires_tier2=True,
        escalation_reason="js_rendered",
        fenced_content="[UNTRUSTED_WEB_CONTENT]Extracted[/UNTRUSTED_WEB_CONTENT]",
        telemetry={},
        backend_kind="blood_browser",
        elapsed_ms=12.5,
    )

    class _FakeAdapter:
        def __init__(self, result: BloodBrowserFetchResult) -> None:
            self._result = result

        def fetch(self, *args: Any, **kwargs: Any) -> BloodBrowserFetchResult:
            return self._result

    cfg = BrowserExecutorConfig(ops_dir=tmp_path / ".ops")
    res_ok = asyncio.run(
        BrowserExecutor(transport=BloodBrowserTransport(_FakeAdapter(ok_result)), config=cfg).execute_task(
            BrowserTask(url="https://example.com/bb", task_id="bb-ok")
        )
    )
    assert res_ok.status == TAB_STATUS_COMPLETED
    assert "Extracted" in res_ok.content
    assert res_ok.metadata.get("requires_tier2") is True
    assert res_ok.metadata.get("escalation_reason") == "js_rendered"

    fail_result = BloodBrowserFetchResult(
        url="https://example.com/bb-fail",
        title="",
        html="",
        markdown="",
        final_url="https://example.com/bb-fail",
        status_code=0,
        ok=False,
        requires_tier2=False,
        escalation_reason=None,
        fenced_content="",
        telemetry={},
        backend_kind="blood_browser",
        elapsed_ms=1.0,
        error="binary unavailable",
    )
    res_fail = asyncio.run(
        BrowserExecutor(transport=BloodBrowserTransport(_FakeAdapter(fail_result)), config=cfg).execute_task(
            BrowserTask(url="https://example.com/bb-fail", task_id="bb-fail")
        )
    )
    assert res_fail.status == TAB_STATUS_FAILED
    assert "binary unavailable" in (res_fail.error or "")


def test_finding5_dynamic_concurrency_governor_ram_available_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.ghost_hands.browser_executor as be_mod

    gov = DynamicConcurrencyGovernor(per_tab_ram_mb=32.0)

    monkeypatch.setattr(
        be_mod,
        "probe_live_host_headroom",
        lambda: {"ram_available_bytes": 32 * 1024 * 1024, "cpu_count": 8},
    )
    assert gov.compute_concurrency(12) == 1

    monkeypatch.setattr(
        be_mod,
        "probe_live_host_headroom",
        lambda: {"ram_available_bytes": 256 * 1024 * 1024, "cpu_count": 8},
    )
    assert gov.compute_concurrency(12) == 8

    monkeypatch.setattr(
        be_mod,
        "probe_live_host_headroom",
        lambda: {"ram_available_bytes": None, "cpu_count": 4},
    )
    assert gov.compute_concurrency(12) <= 4


def test_finding6_max_retries_zero_honored(tmp_path: Path) -> None:
    assert BrowserTask(url="https://example.com").max_retries is None
    with _LoopbackTestServer() as server:
        executor = _make_loopback_executor(tmp_path / ".ops", _server_port(server), max_retries=0)
        res = asyncio.run(
            executor.execute_task(BrowserTask(url=f"{server.base_url}/rate-limited", task_id="rl-0"))
        )
        assert res.attempts == 1
        assert server.hits["/rate-limited"] == 1
        assert res.status == TAB_STATUS_FAILED


def test_finding7_http_error_and_missing_status_fail(tmp_path: Path) -> None:
    class _StaticTransport:
        name = "static"

        def __init__(self, status_code: int | None) -> None:
            self._status = status_code

        async def fetch(self, url: str, **kwargs: Any) -> dict[str, Any]:
            return {"url": url, "status_code": self._status, "headers": {}, "body": "<html><body>x</body></html>"}

        async def action(self, url: str, **kwargs: Any) -> dict[str, Any]:
            return {"url": url, "status_code": self._status, "headers": {}, "body": ""}

        async def close(self) -> None:
            return None

    cfg = BrowserExecutorConfig(ops_dir=tmp_path / ".ops")
    res_500 = asyncio.run(
        BrowserExecutor(transport=_StaticTransport(500), config=cfg).execute_task(
            BrowserTask(url="https://example.com/500", task_id="s-500")
        )
    )
    assert res_500.status == TAB_STATUS_FAILED

    res_none = asyncio.run(
        BrowserExecutor(transport=_StaticTransport(None), config=cfg).execute_task(
            BrowserTask(url="https://example.com/none", task_id="s-none")
        )
    )
    assert res_none.status == TAB_STATUS_FAILED


def test_finding8_execute_tasks_isolates_exceptions_and_propagates_kill_switch(tmp_path: Path) -> None:
    class _FlakyTransport:
        name = "flaky"

        async def fetch(self, url: str, **kwargs: Any) -> dict[str, Any]:
            if "/boom" in url:
                raise TimeoutError("boom")
            return {"url": url, "status_code": 200, "headers": {}, "body": "<html><body>ok</body></html>"}

        async def action(self, url: str, **kwargs: Any) -> dict[str, Any]:
            raise TimeoutError("boom")

        async def close(self) -> None:
            return None

    cfg = BrowserExecutorConfig(ops_dir=tmp_path / ".ops")
    executor = BrowserExecutor(transport=_FlakyTransport(), config=cfg)
    results = asyncio.run(
        executor.execute_tasks(
            [
                BrowserTask(url="https://example.com/boom", task_id="t-boom"),
                BrowserTask(url="https://example.com/ok", task_id="t-ok"),
            ]
        )
    )
    assert len(results) == 2
    assert results[0].status == TAB_STATUS_FAILED
    assert "TimeoutError" in (results[0].error or "")
    assert results[1].status == TAB_STATUS_COMPLETED

    class _KillTransport:
        name = "kill"

        async def fetch(self, url: str, **kwargs: Any) -> dict[str, Any]:
            raise KillSwitchError("halt")

        async def action(self, url: str, **kwargs: Any) -> dict[str, Any]:
            raise KillSwitchError("halt")

        async def close(self) -> None:
            return None

    with pytest.raises(KillSwitchError):
        asyncio.run(
            BrowserExecutor(transport=_KillTransport(), config=cfg).execute_tasks(
                [BrowserTask(url="https://example.com/ks", task_id="t-ks")]
            )
        )


def test_finding9_web_swarm_measure_serial_runs_serial_batch() -> None:
    from fractalpus.ghost_hands.web_swarm import TabTaskSpec, WebSwarmOrchestrator

    class _CountingTransport:
        def __init__(self) -> None:
            self.create_target_calls = 0

        async def send(self, payload: dict[str, Any]) -> dict[str, Any]:
            method = payload.get("method")
            if method == "Target.createTarget":
                self.create_target_calls += 1
                return {"result": {"targetId": f"target-{self.create_target_calls}"}}
            if method == "Target.attachToTarget":
                return {"result": {"sessionId": f"session-{self.create_target_calls}"}}
            if method == "Runtime.evaluate":
                return {"result": {"result": {"value": "ok"}}}
            return {"result": {}}

        async def close(self) -> None:
            return None

    tasks = [
        TabTaskSpec(tab_id="t1", url="https://example.com/1"),
        TabTaskSpec(tab_id="t2", url="https://example.com/2"),
    ]
    base_transport = _CountingTransport()
    base_report = asyncio.run(
        WebSwarmOrchestrator(
            transport=base_transport, browser_mode="cdp", allow_public_https=True
        ).run_tasks_async(tasks, measure_serial=False)
    )
    assert base_report.serial_mode == "estimated_sum"

    serial_transport = _CountingTransport()
    report = asyncio.run(
        WebSwarmOrchestrator(
            transport=serial_transport, browser_mode="cdp", allow_public_https=True
        ).run_tasks_async(tasks, measure_serial=True)
    )
    assert report.serial_mode == "measured"
    assert report.serial_elapsed_s >= 0.0
    assert serial_transport.create_target_calls == base_transport.create_target_calls * 2
    assert serial_transport.create_target_calls >= len(tasks) * 2
