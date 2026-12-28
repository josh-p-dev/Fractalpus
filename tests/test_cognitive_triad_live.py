"""Behavioral proof suite for CognitiveTriad live escalation path (#3097, Epic #2612)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.intel.triad import (
    DEFAULT_TRIAD_S1_MODEL,
    DEFAULT_TRIAD_S2_MODEL,
    CognitiveTriad,
    _normalize_gate_decision,
)


class _LoopbackOpenRouter:
    """Real loopback HTTP server recording outbound requests."""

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


def _ok_completion(content: str, *, model: str = DEFAULT_TRIAD_S2_MODEL) -> tuple[int, dict[str, Any]]:
    return (
        200,
        {
            "id": "gen-w2-03",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        },
    )


def _missing_key_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OpenRouterClient:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    return OpenRouterClient(
        secrets_path=tmp_path / "missing_secrets.json",
        local_config_path=tmp_path / "missing_local.json",
        allow_registry_fallback=False,
        cache_enabled=False,
        fail_open=True,
    )


def test_s1_gate_hold_and_escalate_dispatch_custom_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _missing_key_client(tmp_path, monkeypatch)
    seen: list[dict[str, Any]] = []

    def custom_escalator(payload: dict[str, Any]) -> dict[str, Any]:
        seen.append(payload)
        return {"ticket": f"esc-{payload['outcome']}", "accepted": True}

    for gate_decision in ("hold", "escalate"):
        triad = CognitiveTriad(
            openrouter_client=client,
            jev_fn=lambda _txt, d=gate_decision: {"decision": d, "confidence": 0.42},
            escalation_handler=custom_escalator,
        )
        receipt = triad.run(f"needs {gate_decision}")
        assert receipt.ok is True
        assert receipt.escalated is True
        assert receipt.escalation_handled is True
        assert receipt.escalation_handler_name == "custom_escalator"
        assert receipt.escalation_result == {"ticket": f"esc-{gate_decision}", "accepted": True}
        assert receipt.layers_fired == ("s0_blood", "s1_jev_gate", "s2_agentic_escalation")

        effect = receipt.decision_effect
        assert effect is not None
        assert effect["schema_version"] == "DecisionEffectV1"
        assert effect["producer_id"] == "fractalpus.intel.triad"
        assert effect["claimed_state"] == "EFFECTIVE"
        assert effect["outcome"] == gate_decision
        assert effect["s1_model"] == DEFAULT_TRIAD_S1_MODEL
        assert effect["s2_model"] is None
        assert effect["crash_count"] == 0
        assert effect["behavioral_delta"]["changed"] is True
        assert effect["behavioral_delta"]["s2_skipped"] is True
        assert effect["behavioral_delta"]["escalation_handled"] is True
        assert effect["behavioral_delta"]["escalation_handler_name"] == "custom_escalator"

        d = receipt.to_dict()
        assert d["escalation_handled"] is True
        assert d["escalation_result"] == receipt.escalation_result
        assert d["escalation_handler_name"] == "custom_escalator"
        assert d["decision_effect"] == effect

    assert len(seen) == 2
    assert seen[0]["reason"] == "s1_gate_hold"
    assert seen[1]["reason"] == "s1_gate_escalate"


def test_default_escalation_handler_executes_when_none_provided(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _missing_key_client(tmp_path, monkeypatch)
    triad = CognitiveTriad(
        openrouter_client=client,
        jev_fn=lambda _txt: "escalate",
    )
    receipt = triad.run("risky operation")
    assert receipt.escalated is True
    assert receipt.escalation_handled is True
    assert receipt.escalation_handler_name == "default_escalation_handler"
    assert isinstance(receipt.escalation_result, dict)
    assert receipt.escalation_result["handled"] is True
    assert receipt.escalation_result["status"] == "queued_for_escalation"
    assert receipt.escalation_result["reason"] == "s1_gate_escalate"
    assert receipt.escalation_result["outcome"] == "escalate"
    assert receipt.escalation_result["redacted"] is True


def test_s1_verify_escalate_hold_reject_dispatch_and_emit_effect(tmp_path: Path) -> None:
    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion("candidate reply"))
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-verify-" + "12345678",
            endpoint=srv.url,
            cache_enabled=False,
        )
        for v_decision, expected_outcome in (
            ("escalate", "escalate"),
            ("hold", "hold"),
            ("reject", "escalate"),
        ):
            captured: list[dict[str, Any]] = []

            def verify_handler(payload: dict[str, Any], _cap: list[dict[str, Any]] = captured) -> str:
                _cap.append(payload)
                return f"routed:{payload['reason']}"

            triad = CognitiveTriad(
                openrouter_client=client,
                jev_fn=lambda _txt: {"decision": "act"},
                verify_fn=lambda _inp, _res, d=v_decision: {"decision": d, "note": "flagged"},
                escalation_handler=verify_handler,
            )
            receipt = triad.run("check post-verify")
            assert receipt.ok is False
            assert receipt.escalated is True
            assert receipt.s1_verify_decision == v_decision
            assert receipt.escalation_handled is True
            assert receipt.escalation_result == f"routed:s1_verify_{v_decision}"
            assert receipt.layers_fired == (
                "s0_blood",
                "s1_jev_gate",
                "s2_embedded",
                "s1_jev_verify",
                "s2_agentic_escalation",
            )
            assert receipt.decision_effect is not None
            assert receipt.decision_effect["outcome"] == expected_outcome
            assert receipt.decision_effect["claimed_state"] == "EFFECTIVE"
            assert receipt.decision_effect["crash_count"] == 1
            assert receipt.decision_effect["behavioral_delta"]["changed"] is True
            assert receipt.decision_effect["behavioral_delta"]["s2_skipped"] is False
            assert len(captured) == 1
    finally:
        srv.close()


def test_s2_embedded_failure_dispatches_escalation_handler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _missing_key_client(tmp_path, monkeypatch)
    captured: list[dict[str, Any]] = []

    def fail_handler(payload: dict[str, Any]) -> dict[str, Any]:
        captured.append(payload)
        return {"fallback": "queued"}

    triad = CognitiveTriad(
        openrouter_client=client,
        escalation_handler=fail_handler,
    )
    receipt = triad.run("do work")
    assert receipt.ok is False
    assert receipt.escalated is True
    assert receipt.escalation_handled is True
    assert receipt.escalation_handler_name == "fail_handler"
    assert receipt.escalation_result == {"fallback": "queued"}
    assert receipt.layers_fired == ("s0_blood", "s2_embedded", "s2_agentic_escalation")
    assert captured[0]["reason"] == "s2_embedded_failed"
    assert receipt.decision_effect is not None
    assert receipt.decision_effect["outcome"] == "escalate"
    assert receipt.decision_effect["claimed_state"] == "EFFECTIVE"
    assert receipt.decision_effect["crash_count"] == 1
    assert receipt.decision_effect["s2_model"] == DEFAULT_TRIAD_S2_MODEL


def test_s2_http_request_uses_floor_model_and_zero_caps(tmp_path: Path) -> None:
    assert DEFAULT_TRIAD_S2_MODEL == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion("uncapped ok"))
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-floor-" + "12345678",
            endpoint=srv.url,
            cache_enabled=False,
        )
        triad = CognitiveTriad(openrouter_client=client)
        receipt = triad.run("run uncapped")
    finally:
        srv.close()

    assert receipt.ok is True
    assert receipt.escalated is False
    assert receipt.decision_effect is not None
    assert receipt.decision_effect["outcome"] == "act"
    assert receipt.decision_effect["behavioral_delta"]["changed"] is False
    assert receipt.decision_effect["s2_model"] == DEFAULT_TRIAD_S2_MODEL

    assert len(srv.requests) == 1
    body = srv.requests[0]["body"]
    assert body["model"] == f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
    assert "max_tokens" not in body
    assert body.get("reasoning") != {"effort": "none"}
    assert "budget" not in body
    assert "max_cost" not in body


def test_s0_redacts_secrets_before_s1_s2_and_escalation(tmp_path: Path) -> None:
    fake_sk = "sk-" + "live-secret-" + "9876543210"
    fake_ghp = "ghp_" + "ABCDEFGHIJKLMNOP123456"
    fake_win_home = "C:" + "\\Users\\" + "charlie_dev\\secret\\.env"

    s1_seen: list[str] = []
    esc_seen: list[dict[str, Any]] = []

    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion(f"echo {fake_sk}"))
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-redact-" + "12345678",
            endpoint=srv.url,
            cache_enabled=False,
        )

        def jev_spy(text: str) -> dict[str, Any]:
            s1_seen.append(text)
            return {"decision": "act"}

        def esc_spy(payload: dict[str, Any]) -> dict[str, Any]:
            esc_seen.append(payload)
            return {"ok": True}

        triad = CognitiveTriad(
            openrouter_client=client,
            jev_fn=jev_spy,
            verify_fn=lambda _inp, _res: {"decision": "reject", "detail": f"leaked {fake_ghp}"},
            escalation_handler=esc_spy,
        )
        raw_prompt = f"key={fake_sk} tok={fake_ghp} path={fake_win_home}"
        receipt = triad.run(raw_prompt)
    finally:
        srv.close()

    assert receipt.escalated is True
    for secret in (fake_sk, fake_ghp, "charlie_dev"):
        assert secret not in s1_seen[0]
        assert secret not in srv.requests[0]["raw_body"]
        assert secret not in json.dumps(esc_seen[0])


def test_custom_escalation_handler_exception_is_contained_and_redacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_sk = "sk-" + "boom-secret-" + "1122334455"
    client = _missing_key_client(tmp_path, monkeypatch)

    def exploding_handler(_payload: dict[str, Any]) -> Any:
        raise RuntimeError(f"handler failed with {fake_sk}")

    triad = CognitiveTriad(
        openrouter_client=client,
        jev_fn=lambda _txt: {"decision": "escalate"},
        escalation_handler=exploding_handler,
    )
    receipt = triad.run("trigger boom")
    assert receipt.escalated is True
    assert receipt.escalation_handled is False
    assert receipt.escalation_handler_name == "exploding_handler"
    assert isinstance(receipt.escalation_result, dict)
    assert fake_sk not in receipt.escalation_result["error"]
    assert receipt.decision_effect is not None
    assert receipt.decision_effect["claimed_state"] == "EFFECTIVE"
    assert receipt.decision_effect["behavioral_delta"]["escalation_handled"] is False


def test_normalize_gate_decision_and_unconfigured_default_jev_graceful(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _normalize_gate_decision("Hold") == ("hold", {"decision": "hold"})
    assert _normalize_gate_decision({"action": "ESCALATE", "k": 1}) == (
        "escalate",
        {"action": "ESCALATE", "k": 1},
    )
    assert _normalize_gate_decision(None) == ("act", {"raw": None})
    assert DEFAULT_TRIAD_S1_MODEL == HOSTED_JEV_MODEL_ID

    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    client = _missing_key_client(tmp_path, monkeypatch)
    triad = CognitiveTriad(openrouter_client=client, use_default_jev=True)
    receipt = triad.run("unconfigured jev")
    assert "s1_jev_gate" not in receipt.layers_fired
    assert receipt.escalated is True
    assert receipt.escalation_handled is True


def test_default_jev_gate_invokes_ask_s1_pack_all_tri_state_bands_and_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.smartscripts.jev_s1_adapter as s1_mod

    monkeypatch.setenv("TYPESAFE_API_KEY", "ts-test-key")
    monkeypatch.delenv("JEV_API_KEY", raising=False)

    srv = _LoopbackOpenRouter(lambda req, n: _ok_completion("s2 direct reply"))
    try:
        client = OpenRouterClient(
            api_key="sk-" + "or-triad-s1-" + "12345678",
            endpoint=srv.url,
            cache_enabled=False,
        )

        # 1. All three decide_tri_state confidence bands.
        cases = (
            ("TYPESAFE_API_KEY", 0.95, "act", False, False),
            ("JEV_API_KEY", 0.20, "hold", True, True),
            ("TYPESAFE_API_KEY", 0.60, "escalate", True, True),
        )
        for env_var, confidence, expected_outcome, expect_escalated, expect_s2_skipped in cases:
            monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
            monkeypatch.delenv("JEV_API_KEY", raising=False)
            monkeypatch.setenv(env_var, "test-jev-key")

            calls: list[dict[str, Any]] = []
            esc_calls: list[dict[str, Any]] = []
            requests_before = len(srv.requests)

            def fake_ask_s1_pack(
                state: Any,
                questions: Any,
                *,
                model: str = "",
                caller_scope: str = "",
                _conf: float = confidence,
                _calls: list[dict[str, Any]] = calls,
                **kwargs: Any,
            ) -> s1_mod.JevS1Decision:
                _calls.append(
                    {
                        "state": state,
                        "questions": questions,
                        "model": model,
                        "caller_scope": caller_scope,
                        "kwargs": kwargs,
                    }
                )
                return s1_mod.JevS1Decision(
                    status="ok",
                    answer={"confidence": _conf},
                    answered_model=DEFAULT_TRIAD_S1_MODEL,
                    latency_ms=12.5,
                    call_id=f"call-{_conf}",
                )

            def esc_handler(
                payload: dict[str, Any],
                _esc_calls: list[dict[str, Any]] = esc_calls,
            ) -> dict[str, Any]:
                _esc_calls.append(payload)
                return {"handled": True, "outcome": payload["outcome"]}

            monkeypatch.setattr(s1_mod, "ask_s1_pack", fake_ask_s1_pack)

            triad = CognitiveTriad(
                openrouter_client=client,
                use_default_jev=True,
                escalation_handler=esc_handler,
            )
            receipt = triad.run(f"route confidence={confidence}")

            assert len(calls) == 1
            call = calls[0]
            assert call["model"] == DEFAULT_TRIAD_S1_MODEL
            assert call["caller_scope"] == "fractalpus.intel.triad.s1_gate"
            assert call["state"] == {"text": f"route confidence={confidence}"}
            assert len(call["questions"]) == 1
            assert call["questions"][0]["type"] == "noul"

            assert "s1_jev_gate" in receipt.layers_fired
            assert receipt.s1_gate_decision == expected_outcome
            assert receipt.escalated is expect_escalated
            assert receipt.decision_effect is not None
            assert receipt.decision_effect["outcome"] == expected_outcome
            assert receipt.decision_effect["behavioral_delta"]["s2_skipped"] is expect_s2_skipped

            if expect_escalated:
                assert len(srv.requests) == requests_before
                assert len(esc_calls) == 1
                assert receipt.escalation_handled is True
                assert receipt.layers_fired == (
                    "s0_blood",
                    "s1_jev_gate",
                    "s2_agentic_escalation",
                )
            else:
                assert len(srv.requests) == requests_before + 1
                assert len(esc_calls) == 0
                assert receipt.final_output == "s2 direct reply"
                assert receipt.layers_fired == ("s0_blood", "s1_jev_gate", "s2_embedded")

        # 2. Fail-open when ask_s1_pack returns status="error".
        def error_ask_s1_pack(*args: Any, **kwargs: Any) -> s1_mod.JevS1Decision:
            return s1_mod.JevS1Decision(
                status="error",
                answer=None,
                answered_model=None,
                skipped_reason="upstream failure",
            )

        monkeypatch.setattr(s1_mod, "ask_s1_pack", error_ask_s1_pack)
        err_receipt = CognitiveTriad(openrouter_client=client, use_default_jev=True).run(
            "fail open on error status"
        )
        assert "s1_jev_gate" not in err_receipt.layers_fired
        assert err_receipt.ok is True
        assert err_receipt.escalated is False

        # 3. Fail-open when ask_s1_pack raises RuntimeError.
        def raising_ask_s1_pack(*args: Any, **kwargs: Any) -> s1_mod.JevS1Decision:
            raise RuntimeError("boom")

        monkeypatch.setattr(s1_mod, "ask_s1_pack", raising_ask_s1_pack)
        exc_receipt = CognitiveTriad(openrouter_client=client, use_default_jev=True).run(
            "fail open on exception"
        )
        assert "s1_jev_gate" not in exc_receipt.layers_fired
        assert exc_receipt.ok is True
        assert exc_receipt.escalated is False
    finally:
        srv.close()
