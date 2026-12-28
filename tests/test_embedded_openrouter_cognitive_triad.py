"""Loopback HTTP tests for embedded OpenRouter DeepSeek V4.1-1214 & CognitiveTriad."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    BudgetLedger,
    estimate_openrouter_cost_usd,
)
from fractalpus.commands.intel_cmd import cmd_intel
from fractalpus.intel import (
    OPENROUTER_REFERER,
    OPENROUTER_TITLE,
    CognitiveTriad,
    OpenRouterClient,
    save_openrouter_key,
)


class _LoopbackOpenRouter:
    """Real loopback HTTP server recording outbound requests and serving deterministic replies."""

    def __init__(self, responder: Any) -> None:
        self.requests: list[dict[str, Any]] = []
        self._responder = responder
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                parsed = json.loads(raw_body)
                record = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": parsed,
                    "raw_body": raw_body,
                }
                outer.requests.append(record)
                status, payload = outer._responder(record, len(outer.requests))
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/api/v1/chat/completions"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _ok_completion(content: str, *, model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL, in_tok: int = 1000, out_tok: int = 500) -> tuple[int, dict[str, Any]]:
    return (
        200,
        {
            "id": "gen-test-1",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": in_tok, "completion_tokens": out_tok},
        },
    )


def test_openrouter_request_shape_headers_and_models(tmp_path: Path) -> None:
    srv = _LoopbackOpenRouter(
        lambda req, n: _ok_completion("pong", model=req["body"]["model"], in_tok=1_000_000, out_tok=500_000)
    )
    try:
        ledger = BudgetLedger(tmp_path / "budget.sqlite")
        fake_key = "sk-" + "or-test-key-" + "1234567890"
        client = OpenRouterClient(
            api_key=fake_key,
            endpoint=srv.url,
            cache_path=tmp_path / "cache.sqlite",
            budget_ledger=ledger,
        )
        res_default = client.ask_text("hello default")
        res_fast = client.ask_text("hello fast", fast=True)
        ledger.close()
    finally:
        srv.close()

    assert res_default.ok is True
    assert res_default.text == "pong"
    assert res_default.model == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    # 1M in ($0.02) + 0.5M out ($0.05) = $0.07
    assert res_default.estimated_cost_usd == pytest.approx(0.07)

    assert res_fast.ok is True
    assert res_fast.model == OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL

    assert len(srv.requests) == 2
    h0 = srv.requests[0]["headers"]
    assert h0["authorization"] == f"Bearer {fake_key}"
    assert h0["http-referer"] == OPENROUTER_REFERER
    assert h0["x-title"] == OPENROUTER_TITLE
    assert h0["content-type"] == "application/json"
    assert srv.requests[0]["body"]["model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL
    assert srv.requests[0]["body"]["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "reasoning" not in srv.requests[0]["body"]
    assert srv.requests[1]["body"]["model"] == OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
    assert srv.requests[1]["body"]["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "reasoning" not in srv.requests[1]["body"]


def test_mandatory_pre_egress_redaction_before_http(tmp_path: Path) -> None:
    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion("clean"))
    fake_leaked = "sk-" + "live-secret" + "1234567890"
    fake_win_home = "C:" + "\\Users\\" + "alice_dev\\repo\\.env"
    fake_posix_home = "/home/" + "bob_dev/secrets.txt"
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-auth-header-" + "999999",
            endpoint=srv.url,
            cache_enabled=False,
        )
        leaked_prompt = f"Check key {fake_leaked} and path {fake_win_home} and {fake_posix_home}"
        res = client.ask_text(leaked_prompt)
    finally:
        srv.close()

    assert res.ok is True
    raw_sent = srv.requests[0]["raw_body"]
    assert fake_leaked not in raw_sent
    assert "alice_dev" not in raw_sent
    assert "bob_dev" not in raw_sent
    assert "[REDACTED_API_KEY]" in raw_sent
    assert "<USER_HOME>" in raw_sent


def test_sqlite_cache_hit_skips_http_and_zero_cost(tmp_path: Path) -> None:
    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion("cached-answer", in_tok=500_000, out_tok=100_000))
    try:
        ledger = BudgetLedger(tmp_path / "budget.sqlite")
        client = OpenRouterClient(
            api_key="sk-" + "or-cache-test-" + "123456",
            endpoint=srv.url,
            cache_path=tmp_path / "cache.sqlite",
            budget_ledger=ledger,
        )
        first = client.ask_text("same prompt")
        second = client.ask_text("same prompt")
        snap = ledger.snapshot(DEFAULT_DAILY_EMBEDDED_LLM_SCOPE)
        ledger.close()
    finally:
        srv.close()

    assert len(srv.requests) == 1
    assert first.ok is True and first.cache_hit is False
    assert first.estimated_cost_usd == pytest.approx(0.02)
    assert second.ok is True and second.cache_hit is True
    assert second.text == "cached-answer"
    assert second.estimated_cost_usd == 0.0
    assert snap.spent_usd == pytest.approx(0.02)


def test_budget_pricing_exact_calculation() -> None:
    assert estimate_openrouter_cost_usd(1_000_000, 0) == pytest.approx(0.02)
    assert estimate_openrouter_cost_usd(0, 1_000_000) == pytest.approx(0.10)
    assert estimate_openrouter_cost_usd(1_000_000, 1_000_000) == pytest.approx(0.12)
    assert estimate_openrouter_cost_usd(
        1_000_000, 1_000_000, model="deepseek/deepseek-v4.1-flash-1214:batch"
    ) == pytest.approx(0.15)
    assert estimate_openrouter_cost_usd(1_000_000, 1_000_000, cache_hit=True) == 0.0


def test_micro_agent_tool_call_loop_invokes_s0_callable(tmp_path: Path) -> None:
    def responder(req: dict[str, Any], n: int) -> tuple[int, dict[str, Any]]:
        if n == 1:
            return (
                200,
                {
                    "id": "gen-tool-1",
                    "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "add_numbers",
                                            "arguments": json.dumps({"a": 19, "b": 23}),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                },
            )
        return _ok_completion("The sum is 42.", in_tok=150, out_tok=10)

    srv = _LoopbackOpenRouter(responder)
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-agent-" + "12345678",
            endpoint=srv.url,
            cache_enabled=False,
        )
        res = client.run_micro_agent(
            "What is 19 + 23?",
            tools={"add_numbers": lambda a, b: {"sum": a + b}},
            max_steps=4,
        )
    finally:
        srv.close()

    assert res.ok is True
    assert res.text == "The sum is 42."
    assert len(res.tool_trace) == 1
    assert res.tool_trace[0]["tool"] == "add_numbers"
    assert '"sum": 42' in res.tool_trace[0]["output"]


def test_fail_open_missing_key_and_cognitive_triad_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    missing_client = OpenRouterClient(
        secrets_path=tmp_path / "nonexistent_secrets.json",
        local_config_path=tmp_path / "nonexistent_local.json",
        allow_registry_fallback=False,
        cache_enabled=False,
        fail_open=True,
    )
    missing_res = missing_client.ask_text("hello")
    assert missing_res.ok is False
    assert missing_res.fallback_used is True
    assert missing_res.error == "openrouter_key_missing"

    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion('{"status": "verified"}', in_tok=200, out_tok=50))
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-triad-" + "12345678",
            endpoint=srv.url,
            cache_path=tmp_path / "triad_cache.sqlite",
        )
        triad = CognitiveTriad(
            openrouter_client=client,
            blood_fn=lambda text: text.strip(),
            jev_fn=lambda text: {"decision": "act", "confidence": 0.99},
            verify_fn=lambda inp, res: {"decision": "act"},
        )
        receipt = triad.run("  classify this  ", expect_json=True)
    finally:
        srv.close()

    assert receipt.ok is True
    assert receipt.escalated is False
    assert receipt.parsed_json == {"status": "verified"}
    assert receipt.layers_fired == ("s0_blood", "s1_jev_gate", "s2_embedded", "s1_jev_verify")
    assert receipt.s1_gate_decision == "act"
    assert receipt.s1_verify_decision == "act"

    # Verify S1 escalation path skips S2 embedded
    esc_triad = CognitiveTriad(
        openrouter_client=missing_client,
        jev_fn=lambda text: {"decision": "escalate", "reason": "ambiguous"},
    )
    esc_receipt = esc_triad.run("high risk mutation")
    assert esc_receipt.escalated is True
    assert esc_receipt.layers_fired == ("s0_blood", "s1_jev_gate", "s2_agentic_escalation")


def test_cli_intel_status_never_leaks_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_val = "sk-" + "or-super-secret-value-" + "99999999"
    secrets_file = tmp_path / "secrets.json"
    save_openrouter_key(secret_val, secrets_path=secrets_file)
    monkeypatch.setenv("OPENROUTER_API_KEY", secret_val)

    args = argparse.Namespace(
        intel_cmd="status",
        json=True,
        cache_path=str(tmp_path / "cache.sqlite"),
        budget_path=str(tmp_path / "budget.sqlite"),
    )
    rc = cmd_intel(args)
    out = capsys.readouterr().out
    assert rc == 0
    assert secret_val not in out
    parsed = json.loads(out)
    assert parsed["configured"] is True
    assert parsed["key_present"] is True
    assert parsed["pricing"]["default_model"] == OPENROUTER_DEEPSEEK_V41_1214_MODEL

    # Also verify auth --set-key-stdin and probe --json
    stdin_secret = "sk-" + "or-from-stdin-" + "123456"
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_secret + "\n"))
    auth_args = argparse.Namespace(
        intel_cmd="auth",
        set_key_stdin=True,
        secrets_path=str(tmp_path / "stdin_secrets.json"),
        json=True,
    )
    assert cmd_intel(auth_args) == 0
    auth_out = capsys.readouterr().out
    assert stdin_secret not in auth_out
    assert json.loads(auth_out)["configured"] is True


def test_cli_live_entrypoint_intel_status_and_probe(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.cli import main as cli_main

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    rc = cli_main(["intel", "probe", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["command"] == "probe"
    assert payload["redactor_ok"] is True
    assert "s0_blood" in payload["triad_layers_checked"]
    assert "s1_jev_gate" in payload["triad_layers_checked"]
