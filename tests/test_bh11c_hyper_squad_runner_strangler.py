"""Unit tests for BH-11C (#9524) strangler-fig extraction of hyper_squad_runner helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from fractalpus.sovereign import hyper_squad_runner as runner_mod
from fractalpus.sovereign.ephemeral_mind import EphemeralMindReceipt
from fractalpus.strangler_cells import hyper_squad_runner_helpers as helpers_mod


def test_reexport_identity_for_extracted_helpers() -> None:
    symbols = (
        "AIMDBackpressureController",
        "_axis_val_to_sign",
        "_build_default_cartridge",
        "_coerce_task_spec",
        "_detect_available_ram_mb",
        "_extract_rate_limit_info",
        "_get_header_case_insensitive",
        "_http_post_json",
        "_is_valid_unit_score",
        "_normalize_daily_budget_usd",
        "_parse_retry_after_header",
        "_select_hyper_squad_provider_route",
        "_strip_json_fences",
        "aggregate_jev_three_outcomes",
        "calibrate_sigma_from_pilot",
        "compile_persona_prompt",
        "normalize_persona_code",
    )
    for name in symbols:
        assert getattr(runner_mod, name) is getattr(helpers_mod, name), name


def test_normalize_persona_code_and_sigma_calibration() -> None:
    assert helpers_mod.normalize_persona_code("+-+-+") == "+-+-+"
    profile = SimpleNamespace(
        extraversion=0.5,
        agreeableness=-0.2,
        conscientiousness="+",
        neuroticism="-",
        openness=0.0,
    )
    assert helpers_mod.normalize_persona_code(profile) == "+-+-+"
    with pytest.raises(ValueError):
        helpers_mod.normalize_persona_code("bad")

    assert helpers_mod.calibrate_sigma_from_pilot([1.0]) == 1.0
    sigma = helpers_mod.calibrate_sigma_from_pilot([1.0, 2.0, 3.0, 4.0])
    assert sigma > 0.0


def test_budget_score_and_json_fence_helpers() -> None:
    assert helpers_mod._normalize_daily_budget_usd(None) is None
    assert helpers_mod._normalize_daily_budget_usd("uncapped") is None
    assert helpers_mod._normalize_daily_budget_usd("2.5") == 2.5
    with pytest.raises(ValueError):
        helpers_mod._normalize_daily_budget_usd(0.0)
    with pytest.raises(ValueError):
        helpers_mod._normalize_daily_budget_usd(True)

    assert helpers_mod._is_valid_unit_score(0.0) is True
    assert helpers_mod._is_valid_unit_score(1.0) is True
    assert helpers_mod._is_valid_unit_score(1.1) is False
    assert helpers_mod._is_valid_unit_score(False) is False

    fenced = "```json\n{\"ok\": true}\n```"
    assert helpers_mod._strip_json_fences(fenced) == '{"ok": true}'


def test_retry_after_and_rate_limit_header_parsing() -> None:
    assert helpers_mod._parse_retry_after_header("3.5") == 3.5
    assert helpers_mod._parse_retry_after_header("-2") == 0.0
    assert helpers_mod._parse_retry_after_header("invalid") is None
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    delta = helpers_mod._parse_retry_after_header(
        "Fri, 01 Jan 2027 12:00:10 GMT", now_utc=now
    )
    assert delta == pytest.approx(10.0)

    err = HTTPError(
        url="https://example.invalid",
        code=429,
        msg="Too Many Requests",
        hdrs={"retry-after": "1.25"},  # type: ignore[arg-type]
        fp=None,
    )
    is_rl, retry_after = helpers_mod._extract_rate_limit_info(err)
    assert is_rl is True
    assert retry_after == 1.25


def test_coerce_task_spec_and_aimd_controller() -> None:
    spec, task_input = helpers_mod._coerce_task_spec(
        {"context_slice": "ctx", "task_input": {"k": "v"}, "persona_code": "+++++"},
        0,
        default_model="demo-model",
        default_endpoint="https://example.invalid/chat",
        default_timeout=15.0,
        default_retries=2,
        default_redact=True,
    )
    assert spec.model == "demo-model"
    assert spec.cartridge.persona_code == "+++++"
    assert task_input == {"k": "v"}

    ctrl = helpers_mod.AIMDBackpressureController(
        requested_tasks=20, available_ram_mb=400, ram_mb_per_mind=10.0
    )
    assert ctrl.current_window == 20
    new_win, delay = ctrl.on_rate_limit(0.5)
    assert new_win == 10
    assert delay == 0.5
    assert ctrl.on_success() == 14


def test_aggregate_jev_three_outcomes_empty_and_populated() -> None:
    empty = helpers_mod.aggregate_jev_three_outcomes(())
    assert empty["aggregate_outcome"] == "hold"
    assert empty["outcome_counts"] == {"act": 0, "escalate": 0, "hold": 0}

    receipt = EphemeralMindReceipt(
        mind_id="m1",
        cartridge_id="c1",
        turns_used=1,
        dissolved=True,
        output={"confidence": 0.99, "disagreement": 0.0, "perturbation_delta": 0.0},
        output_schema_ok=True,
        tokens_in=10,
        tokens_out=5,
        estimated_cost_usd=0.0,
        latency_ms=1.0,
        lessons_extracted=(),
        ok=True,
        error=None,
    )
    agg = helpers_mod.aggregate_jev_three_outcomes([receipt])
    assert agg["aggregate_outcome"] == "act"
    assert agg["per_mind_outcomes"]["m1"] == "act"


def test_live_entrypoint_hyper_squad_runner_exercises_helpers() -> None:
    calls: list[dict[str, object]] = []
    sleeps: list[float] = []

    def fake_client(payload: dict[str, object]) -> dict[str, object]:
        calls.append(payload)
        if len(calls) == 1:
            raise HTTPError(
                url="https://example.invalid/chat",
                code=429,
                msg="Too Many Requests",
                hdrs={"Retry-After": "0.0"},  # type: ignore[arg-type]
                fp=None,
            )
        return {
            "choices": [
                {
                    "message": {
                        "content": (
                            '```json\n'
                            '{"confidence": 0.95, "disagreement": 0.05, "perturbation_delta": 0.02}\n'
                            '```'
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8},
        }

    runner = runner_mod.HyperSquadRunner(
        daily_budget_usd="uncapped",
        model="demo-model",
        endpoint="https://example.invalid/chat",
        max_retries=2,
        redact_egress=True,
    )
    result = runner.run(
        [
            {
                "context_slice": "live entrypoint check",
                "task_input": {"probe": "bh11c"},
                "persona_code": "+-+-+",
                "mind_id": "m-live-1",
            }
        ],
        client_fn=fake_client,
        sleep_fn=lambda delay: sleeps.append(delay),
        available_ram_mb=512,
    )

    assert result.ok is True
    assert result.succeeded_minds == 1
    assert result.failed_minds == 0
    assert result.accounting.retries_429 == 1
    assert sleeps == [0.0]
    assert result.portal_chain_verified is True
    assert result.receipts[0].output == {
        "confidence": 0.95,
        "disagreement": 0.05,
        "perturbation_delta": 0.02,
    }
    assert result.aggregate_outcome == "act"
    assert result.outcome_counts["act"] == 1
    assert result.backpressure_telemetry["rate_limit_events"] == 1
    assert result.backpressure_telemetry["success_events"] == 1

