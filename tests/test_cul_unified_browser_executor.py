"""Behavioral contract tests for the unified BrowserExecutor and thin CUL shims."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from fractalpus.cul.browser_executor import (
    AIMDBackoffController,
    BLOCKED_SSRF_MARKER,
    BrowserExecutor,
    BrowserExecutorConfig,
    BrowserTask,
    DynamicConcurrencyGovernor,
    IMMUTABLE_HARD_WALLS,
    LoopbackHttpTransport,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    check_kill_switch,
    detect_immutable_wall,
    is_kill_switch_engaged,
    parse_retry_after,
    validate_navigation_url,
)
from fractalpus.cul.errors import KillSwitchError
from fractalpus.cul.tier_policy import SignedLoopbackGrant, SsrfBlockedError, is_fenced_web_content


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
        assert len(results) == 7
        for res in results:
            assert res.status == TAB_STATUS_COMPLETED
            assert res.status_code == 200
            assert res.wall is None
            assert is_fenced_web_content(res.fenced_content)
            assert "[UNTRUSTED_WEB_CONTENT" in res.fenced_content
            assert "[/UNTRUSTED_WEB_CONTENT]" in res.fenced_content
        assert any("Payload for /page-0" in r.content for r in results)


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

    kill_file = ops_dir / "cul_kill_switch"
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
    from fractalpus.cul import (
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


def test_emit_cul_decision_effect_alias_and_export() -> None:
    from fractalpus.cul import browser_executor
    from fractalpus.cul.browser_executor import (
        _emit_cul_decision_effect,
        emit_cul_decision_effect,
    )

    assert emit_cul_decision_effect is _emit_cul_decision_effect
    assert "emit_cul_decision_effect" in browser_executor.__all__


def test_emit_cul_decision_effect_effective_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul.browser_executor import _emit_cul_decision_effect
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    captured: list[tuple[str, dict[str, Any]]] = []

    def _fake_record(organ_id: str, **kwargs: Any) -> dict[str, Any]:
        captured.append((organ_id, kwargs))
        return {"id": "rec-1"}

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _fake_record)

    ops_dir = tmp_path / ".ops"
    result = _emit_cul_decision_effect(
        "fractalpus.cul.browser_executor",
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
    assert organ_id == "fractalpus.cul.browser_executor"
    assert call["phase"] == "cul:test_action"
    assert call["invoked"] is True
    assert call["effective"] is True
    assert call["detail"] == {"action": "test_action", "k": "v"}
    contract = call["decision_contract"]
    effect = call["decision_effect"]
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"] == "fractalpus.cul.browser_executor"
    assert contract["identified_consumer"] == "test_consumer"
    assert effect["schema_version"] == "DecisionEffectV1"
    assert effect["claimed_state"] == "EFFECTIVE"
    assert effect["behavioral_delta"]["changed"] is True
    assert effect["behavioral_delta"]["before"] == "a"
    assert effect["behavioral_delta"]["after"] == "b"
    assert effect["behavioral_delta"]["receipt_id"] == "rcpt-1"


def test_emit_cul_decision_effect_invoked_and_crash_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul.browser_executor import emit_cul_decision_effect
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    captured: list[tuple[str, dict[str, Any]]] = []

    def _fake_record(organ_id: str, **kwargs: Any) -> dict[str, Any]:
        captured.append((organ_id, kwargs))
        return {"id": "rec-2"}

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _fake_record)

    emit_cul_decision_effect(
        "fractalpus.cul.browser_executor",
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


def test_emit_cul_decision_effect_fail_safe_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus.cul.browser_executor import _emit_cul_decision_effect
    import fractalpus.octopus_ledger.emitter as ledger_emitter

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(ledger_emitter, "record_organ_activation", _boom)

    result = _emit_cul_decision_effect(
        "fractalpus.cul.browser_executor",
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
