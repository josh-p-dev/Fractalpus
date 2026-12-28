"""Comprehensive behavioral tests for MG11 1000-way HyperSquad & zero-spoon routing."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from email.message import Message
import importlib.util
import io
import json
from pathlib import Path
import threading
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

import pytest

from fractalpus.anti_sandbag_auditor import (
    DETECTOR_INVENTED_PARALLEL_CAP,
    detect_invented_parallel_caps,
    scan_python_for_hard_cap_slop,
)
from fractalpus.budget.ledger import (
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_openrouter_cost_usd,
)
from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    normalize_daily_budget_usd,
)
from fractalpus.intel.provider_router import (
    normalize_budget_policy,
    select_provider_route,
)
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindReceipt,
    EphemeralMindSpec,
    IndividualCartridge,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SWEEP_SCRIPT_PATH = REPO_ROOT / "scripts" / "run_100mind_sovereign_sweep.py"

_UNLIMITED_TOPOLOGY_CONFIG: dict[str, Any] = {
    "topology": {
        "max_parallel_l1": "unlimited",
        "max_parallel_l2_per_l1": "unlimited",
        "max_workers_per_l2": "unlimited",
        "max_parallel_l3_per_l2": "unlimited",
        "max_subagents_per_l3": "unlimited",
    }
}


def _synthetic_openrouter_secret() -> str:
    """Construct a synthetic OpenRouter-style token dynamically at runtime."""
    return "sk-or-" + "v1-" + "TEST" + "000000000000"


def _synthetic_win_user_path() -> str:
    """Construct a synthetic Windows user-home path dynamically at runtime."""
    return "C:\\Users\\" + "sample_user\\secret.txt"


def _synthetic_posix_user_path() -> str:
    """Construct a synthetic POSIX user-home path dynamically at runtime."""
    return "/home/" + "sample_user/private.env"


def _load_sweep_module() -> Any:
    """Load scripts/run_100mind_sovereign_sweep.py via importlib without sys.path edits."""
    assert SWEEP_SCRIPT_PATH.is_file(), f"Expected sweep script at {SWEEP_SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location(
        "mg11_run_100mind_sovereign_sweep",
        str(SWEEP_SCRIPT_PATH),
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_hyper_squad_module() -> Any:
    from fractalpus.sovereign import hyper_squad_runner

    return hyper_squad_runner


class _FakeHTTPResponse:
    def __init__(self, payload: Mapping[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _make_completion_payload(
    *,
    content_obj: Mapping[str, Any] | str,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    prompt_tokens: int = 100,
    completion_tokens: int = 50,
) -> dict[str, Any]:
    text = content_obj if isinstance(content_obj, str) else json.dumps(dict(content_obj))
    return {
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }


def _make_mind_spec(
    idx: int,
    *,
    context_slice: Any = None,
    output_schema: Mapping[str, Any] | None = None,
    max_retries: int = 3,
) -> EphemeralMindSpec:
    cartridge = IndividualCartridge(
        cartridge_id=f"mg11_organ_auditor_{idx}",
        specialty="organ_activation_audit",
        system_prompt="Return strict JSON assessment with confidence scores.",
        routing_mode="fast",
        reasoning_effort="none",
    )
    return EphemeralMindSpec(
        cartridge=cartridge,
        context_slice=context_slice if context_slice is not None else {"organ": f"mod_{idx}"},
        max_turns=1,  # anti-spoon-exempt: single-shot stateless ephemeral mind fixture
        output_schema=output_schema,
        mind_id=f"mind-{idx:04d}",
        max_retries=max_retries,
    )


def _make_rate_limit_error(retry_after: str | None = "0.02") -> urllib_error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib_error.HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=429,
        msg="Too Many Requests",
        hdrs=headers,
        fp=io.BytesIO(b'{"error":"rate_limited"}'),
    )


# ---------------------------------------------------------------------------
# (a) Zero-spoon uncapped budget vs explicit numeric budget ceiling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_value",
    [
        None,
        "",
        "   ",
        "unlimited",
        " UNLIMITED ",
        "none",
        "None",
        "null",
        "NULL",
        "uncapped",
        " Uncapped ",
        "inf",
        "INF",
        "infinity",
        " Infinity ",
    ],
)
def test_budget_normalization_uncapped_tokens(raw_value: Any) -> None:
    policy = normalize_budget_policy(raw_value)
    assert policy == {"daily_budget_usd": None, "uncapped": True, "mode": "unlimited"}
    assert normalize_daily_budget_usd(raw_value) is None


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (1, 1.0),
        (2.5, 2.5),
        ("0.25", 0.25),
        ("  12.75 ", 12.75),
        (1e-5, 1e-5),
    ],
)
def test_budget_normalization_positive_numeric(raw_value: Any, expected: float) -> None:
    policy = normalize_budget_policy(raw_value)
    assert policy["uncapped"] is False
    assert policy["mode"] == "capped"
    assert policy["daily_budget_usd"] == pytest.approx(expected)
    assert normalize_daily_budget_usd(raw_value) == pytest.approx(expected)


@pytest.mark.parametrize(
    "bad_value",
    [
        True,
        False,
        0,
        0.0,
        -1,
        -0.01,
        "0",
        "-5.0",
        float("nan"),
        float("inf"),
        float("-inf"),
        "nan",
        "not_a_budget",
        [],
        {},
    ],
)
def test_budget_normalization_rejects_invalid_values(bad_value: Any) -> None:
    with pytest.raises(ValueError):
        normalize_budget_policy(bad_value)
    with pytest.raises(ValueError):
        normalize_daily_budget_usd(bad_value)


@pytest.mark.parametrize("task_kind", ["hyper_squad", "sovereign_sweep", "high_throughput"])
def test_select_provider_route_hyper_squad_uncapped_floor(task_kind: str) -> None:
    route = select_provider_route(
        task_kind=task_kind,
        daily_budget_usd="unlimited",
        auto_provider_routing=True,
    )
    assert route["mode"] == "floor"
    assert route["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "max_price" not in route["provider"]
    assert route["reasoning"] is None
    assert route["daily_budget_usd"] is None
    assert route["uncapped"] is True
    assert route["budget_mode"] == "unlimited"
    assert route["auto_provider_routing"] is True


def test_select_provider_route_capped_and_routing_disabled() -> None:
    route = select_provider_route(
        task_kind="hyper_squad",
        daily_budget_usd="3.5",
        auto_provider_routing=False,
    )
    assert route["daily_budget_usd"] == pytest.approx(3.5)
    assert route["uncapped"] is False
    assert route["budget_mode"] == "capped"
    assert route["auto_provider_routing"] is False
    assert route["provider"]["allow_fallbacks"] is False


def test_select_provider_route_preserves_existing_modes() -> None:
    floor_route = select_provider_route(task_kind="bulk_logs")
    assert floor_route["mode"] == "floor"
    assert floor_route["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "max_price" not in floor_route["provider"]
    assert floor_route["uncapped"] is True
    assert floor_route["budget_mode"] == "unlimited"

    balanced_route = select_provider_route(task_kind="general")
    assert balanced_route["mode"] == "balanced"
    assert balanced_route["provider"] == {"sort": "price", "allow_fallbacks": True}
    assert "max_price" not in balanced_route["provider"]

    deep_route = select_provider_route(task_kind="auto_composer")
    assert deep_route["mode"] == "deep_reasoning"
    assert deep_route["provider"]["sort"] == "price"
    assert deep_route["reasoning"] == {"effort": "high"}

    eu_route = select_provider_route(privacy_mode="eu_in_region")
    assert eu_route["mode"] == "eu_in_region"
    assert eu_route["base_url"].startswith("https://eu.openrouter.ai/")
    assert eu_route["provider"]["data_collection"] == "deny"
    assert eu_route["provider"]["sort"] == "price"


@pytest.mark.parametrize("uncapped_arg", [None, "unlimited", "null"])
def test_openrouter_client_uncapped_never_blocks_and_tracks_usage(
    monkeypatch: pytest.MonkeyPatch,
    uncapped_arg: Any,
) -> None:
    captured_payloads: list[dict[str, Any]] = []

    def fake_urlopen(req: urllib_request.Request, timeout: float = 30.0) -> _FakeHTTPResponse:
        body = json.loads(req.data.decode("utf-8"))
        captured_payloads.append(body)
        return _FakeHTTPResponse(
            _make_completion_payload(
                content_obj="ok",
                prompt_tokens=2000,
                completion_tokens=1000,
            )
        )

    monkeypatch.setattr(urllib_request, "urlopen", fake_urlopen)

    client = OpenRouterClient(
        api_key=_synthetic_openrouter_secret(),
        allow_registry_fallback=False,
        cache_enabled=False,
        cache_path=None,
        daily_budget_usd=uncapped_arg,
        auto_provider_routing=True,
        fail_open=False,
    )
    assert client.daily_budget_usd is None

    for idx in range(5):
        res = client.ask_text(f"ping {idx}", use_cache=False)
        assert res.ok is True

    expected_cost_per_call = float(
        estimate_openrouter_cost_usd(2000, 1000, model=OPENROUTER_DEEPSEEK_V41_1214_MODEL) or 0.0
    )
    summary = client.usage_summary()
    assert summary["daily_budget_usd"] is None
    assert summary["uncapped"] is True
    assert summary["budget_mode"] == "unlimited"
    assert summary["total_requests"] == 5
    assert summary["total_input_tokens"] == 10000
    assert summary["total_output_tokens"] == 5000
    assert summary["total_spent_usd"] == pytest.approx(expected_cost_per_call * 5)
    assert summary["cache_hits"] == 0
    assert len(captured_payloads) == 5
    assert captured_payloads[0]["provider"]["allow_fallbacks"] is True


def test_openrouter_client_explicit_numeric_ceiling_enforced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_urlopen(req: urllib_request.Request, timeout: float = 30.0) -> _FakeHTTPResponse:
        nonlocal calls
        calls += 1
        return _FakeHTTPResponse(
            _make_completion_payload(
                content_obj="first",
                prompt_tokens=1000,
                completion_tokens=1000,
            )
        )

    monkeypatch.setattr(urllib_request, "urlopen", fake_urlopen)

    # First call costs 0.00012 USD (1000*0.02/1e6 + 1000*0.10/1e6), exceeding 0.0001 after commit.
    client_open = OpenRouterClient(
        api_key=_synthetic_openrouter_secret(),
        allow_registry_fallback=False,
        cache_enabled=False,
        cache_path=None,
        daily_budget_usd=0.0001,  # anti-spoon-exempt: explicit numeric budget ceiling test fixture
        fail_open=True,
    )
    first = client_open.ask_text("call-1", use_cache=False)
    assert first.ok is True
    second = client_open.ask_text("call-2", use_cache=False)
    assert second.ok is False
    assert second.error is not None
    assert second.error.startswith("daily_budget_exceeded:")
    assert calls == 1

    summary = client_open.usage_summary()
    assert summary["uncapped"] is False
    assert summary["budget_mode"] == "capped"
    assert summary["daily_budget_usd"] == pytest.approx(0.0001)
    assert summary["total_requests"] == 1
    assert summary["total_spent_usd"] == pytest.approx(0.00012)

    client_strict = OpenRouterClient(
        api_key=_synthetic_openrouter_secret(),
        allow_registry_fallback=False,
        cache_enabled=False,
        cache_path=None,
        daily_budget_usd=0.0001,  # anti-spoon-exempt: explicit numeric budget ceiling test fixture
        fail_open=False,
    )
    assert client_strict.ask_text("strict-1", use_cache=False).ok is True
    with pytest.raises(InsufficientBudgetError, match="daily_budget_exceeded"):
        client_strict.ask_text("strict-2", use_cache=False)
    assert calls == 2


# ---------------------------------------------------------------------------
# (b) AIMDBackpressureController
# ---------------------------------------------------------------------------


def test_aimd_scales_to_1000_when_headroom_permits() -> None:
    mod = _load_hyper_squad_module()
    ctrl = mod.AIMDBackpressureController(
        requested_tasks=1000,
        os_cpu_count=16,
        available_ram_mb=16384,
        ram_mb_per_mind=4.0,
        additive_step=4,
        multiplicative_beta=0.5,
    )
    for _ in range(300):
        ctrl.on_success()
    assert ctrl.current_window == 1000
    assert ctrl.peak_window == 1000
    telemetry = ctrl.telemetry()
    assert telemetry["current_window"] == 1000
    assert telemetry["peak_window"] == 1000
    assert telemetry["rate_limit_events"] == 0
    assert telemetry["retry_after_total_s"] == pytest.approx(0.0)


def test_aimd_scales_by_ram_headroom_without_hardcoded_constant() -> None:
    mod = _load_hyper_squad_module()
    low_ctrl = mod.AIMDBackpressureController(
        requested_tasks=1000,
        os_cpu_count=16,
        available_ram_mb=100,
        ram_mb_per_mind=4.0,
        additive_step=4,
    )
    mid_ctrl = mod.AIMDBackpressureController(
        requested_tasks=1000,
        os_cpu_count=16,
        available_ram_mb=800,
        ram_mb_per_mind=4.0,
        additive_step=4,
    )
    high_ctrl = mod.AIMDBackpressureController(
        requested_tasks=1000,
        os_cpu_count=16,
        available_ram_mb=16384,
        ram_mb_per_mind=4.0,
        additive_step=4,
    )
    for _ in range(400):
        low_ctrl.on_success()
        mid_ctrl.on_success()
        high_ctrl.on_success()

    assert 1 <= low_ctrl.current_window < mid_ctrl.current_window < high_ctrl.current_window
    assert low_ctrl.current_window < 100
    assert high_ctrl.current_window == 1000


def test_aimd_rate_limit_multiplicative_decrease_and_additive_recovery() -> None:
    mod = _load_hyper_squad_module()
    ctrl = mod.AIMDBackpressureController(
        requested_tasks=200,
        os_cpu_count=8,
        available_ram_mb=8192,
        ram_mb_per_mind=4.0,
        additive_step=4,
        multiplicative_beta=0.5,
    )
    for _ in range(100):
        ctrl.on_success()
    peak_before = ctrl.current_window
    assert peak_before == 200

    new_win, delay = ctrl.on_rate_limit(retry_after_s=2.5)
    assert new_win == max(1, int(peak_before * 0.5))
    assert ctrl.current_window == new_win
    assert delay == pytest.approx(2.5)
    assert ctrl.rate_limit_events == 1
    assert ctrl.retry_after_total_s == pytest.approx(2.5)

    second_win, second_delay = ctrl.on_rate_limit(retry_after_s=1.25)
    assert second_win == max(1, int(new_win * 0.5))
    assert second_delay == pytest.approx(1.25)
    assert ctrl.rate_limit_events == 2
    assert ctrl.retry_after_total_s == pytest.approx(3.75)
    assert ctrl.min_window <= second_win

    recovered_step = ctrl.on_success()
    assert recovered_step == min(peak_before, second_win + 4)

    for _ in range(100):
        ctrl.on_success()
    assert ctrl.current_window == peak_before

    telemetry = ctrl.telemetry()
    assert telemetry["current_window"] == peak_before
    assert telemetry["peak_window"] == peak_before
    assert telemetry["min_window"] == ctrl.min_window
    assert telemetry["rate_limit_events"] == 2
    assert telemetry["retry_after_total_s"] == pytest.approx(3.75)


# ---------------------------------------------------------------------------
# (c) HyperSquadRunner: 120+ concurrent micro-minds, portal redaction,
#     Jev 1.16 3-outcome aggregation, exact accounting, 429 AIMD retry
# ---------------------------------------------------------------------------


def test_aggregate_jev_three_outcomes_deterministic_and_custom() -> None:
    mod = _load_hyper_squad_module()
    r_act = EphemeralMindReceipt(
        mind_id="m-act",
        cartridge_id="c",
        turns_used=1,
        dissolved=True,
        output={"confidence": 0.94, "disagreement": 0.03, "perturbation_delta": 0.02},
        output_schema_ok=True,
        tokens_in=10,
        tokens_out=5,
        estimated_cost_usd=0.0,
        latency_ms=1.0,
        ok=True,
    )
    r_missing = EphemeralMindReceipt(
        mind_id="m-missing",
        cartridge_id="c",
        turns_used=1,
        dissolved=True,
        output={"summary": "no scores"},
        output_schema_ok=True,
        tokens_in=10,
        tokens_out=5,
        estimated_cost_usd=0.0,
        latency_ms=1.0,
        ok=True,
    )
    r_failed = EphemeralMindReceipt(
        mind_id="m-failed",
        cartridge_id="c",
        turns_used=1,
        dissolved=True,
        output=None,
        output_schema_ok=False,
        tokens_in=0,
        tokens_out=0,
        estimated_cost_usd=0.0,
        latency_ms=1.0,
        ok=False,
        error="timeout",
    )

    clean = mod.aggregate_jev_three_outcomes([r_act], secret_redacted_count=0)
    assert clean["aggregator_mode"] == "deterministic_perturbation_gate"
    assert clean["outcome_counts"] == {"act": 1, "escalate": 0, "hold": 0}
    assert clean["per_mind_outcomes"]["m-act"] == "act"
    assert clean["aggregate_outcome"] == "act"

    redacted = mod.aggregate_jev_three_outcomes([r_act], secret_redacted_count=1)
    assert redacted["outcome_counts"]["escalate"] == 1
    assert redacted["per_mind_outcomes"]["m-act"] == "escalate"
    assert redacted["aggregate_outcome"] == "escalate"

    mixed = mod.aggregate_jev_three_outcomes(
        [r_act, r_missing, r_failed],
        secret_redacted_count=0,
    )
    assert mixed["per_mind_outcomes"]["m-act"] == "act"
    assert mixed["per_mind_outcomes"]["m-missing"] == "hold"
    assert mixed["per_mind_outcomes"]["m-failed"] == "hold"
    assert mixed["outcome_counts"] == {"act": 1, "escalate": 0, "hold": 2}
    assert mixed["aggregate_outcome"] == "hold"

    def custom_jev(items: Any) -> dict[str, Any]:
        return {
            "aggregate_outcome": "escalate",
            "per_mind_outcomes": {str(item["mind_id"]): "escalate" for item in items},
        }

    custom = mod.aggregate_jev_three_outcomes([r_act], jev_aggregator_fn=custom_jev)
    assert custom["aggregator_mode"] == "jev_s1"
    assert custom["aggregate_outcome"] == "escalate"
    assert custom["per_mind_outcomes"]["m-act"] == "act"


def test_hyper_squad_runner_125_concurrent_minds_redaction_and_accounting() -> None:
    mod = _load_hyper_squad_module()
    secret = _synthetic_openrouter_secret()
    win_path = _synthetic_win_user_path()
    posix_path = _synthetic_posix_user_path()

    total = 125
    tasks = [
        _make_mind_spec(
            idx,
            context_slice=(
                {
                    "organ": f"fractalpus.mod_{idx}",
                    "note": f"secret={secret} win={win_path} posix={posix_path}",
                }
                if idx < 3
                else {"organ": f"fractalpus.mod_{idx}"}
            ),
        )
        for idx in range(total)
    ]

    lock = threading.Lock()
    observed_payloads: list[dict[str, Any]] = []
    saw_provider_nitro = True

    async def fake_async_client(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal saw_provider_nitro
        await asyncio.sleep(0.005)
        serialized = json.dumps(payload)
        assert secret not in serialized
        assert ("TEST" + "000000000000") not in serialized
        assert win_path not in serialized
        assert posix_path not in serialized
        assert "sample_user" not in serialized
        prov = payload.get("provider")
        if not isinstance(prov, Mapping) or prov.get("sort") != "price":
            saw_provider_nitro = False
        with lock:
            observed_payloads.append(payload)
        return _make_completion_payload(
            content_obj={
                "confidence": 0.93,
                "disagreement": 0.04,
                "perturbation_delta": 0.02,
                "disposition": "wire_live",
            },
            prompt_tokens=150,
            completion_tokens=40,
        )

    runner = mod.HyperSquadRunner(
        api_key=_synthetic_openrouter_secret(),
        daily_budget_usd=None,
        auto_provider_routing=True,
        redact_egress=True,
    )
    result = asyncio.run(
        runner.run_async(
            tasks,
            client_fn=fake_async_client,
            os_cpu_count=16,
            available_ram_mb=16384,
        )
    )

    assert result.ok is True
    assert result.total_minds == total
    assert result.succeeded_minds + result.failed_minds == result.total_minds
    assert result.succeeded_minds == total
    assert result.failed_minds == 0
    assert result.portal_chain_verified is True
    assert saw_provider_nitro is True
    assert len(observed_payloads) == total

    assert result.portal_redactions["secret_redacted_count"] >= 3
    assert result.portal_redactions["local_path_redacted_count"] >= 6

    receipt_in = sum(r.tokens_in for r in result.receipts)
    receipt_out = sum(r.tokens_out for r in result.receipts)
    receipt_cost = sum(r.estimated_cost_usd for r in result.receipts)
    assert result.accounting.uncapped is True
    assert result.accounting.daily_budget_usd is None
    assert result.accounting.total_input_tokens == receipt_in == total * 150
    assert result.accounting.total_output_tokens == receipt_out == total * 40
    assert result.accounting.total_cost_usd == pytest.approx(receipt_cost)
    assert result.accounting.total_cost_usd > 0.0
    assert result.accounting.peak_in_flight > 1

    assert sum(result.outcome_counts.values()) == total
    assert result.outcome_counts["escalate"] >= 3


def test_hyper_squad_runner_redacts_windows_user_path_only() -> None:
    mod = _load_hyper_squad_module()
    win_path = _synthetic_win_user_path()
    observed: list[str] = []

    def fake_client(payload: dict[str, Any]) -> dict[str, Any]:
        observed.append(json.dumps(payload))
        return _make_completion_payload(
            content_obj={
                "confidence": 0.92,
                "disagreement": 0.04,
                "perturbation_delta": 0.02,
            },
            prompt_tokens=40,
            completion_tokens=20,
        )

    spec = _make_mind_spec(0, context_slice={"note": f"path={win_path}"})
    runner = mod.HyperSquadRunner(
        api_key=_synthetic_openrouter_secret(),
        daily_budget_usd=None,
        auto_provider_routing=True,
        redact_egress=True,
    )
    result = runner.run([spec], client_fn=fake_client, os_cpu_count=4, available_ram_mb=4096)

    assert result.ok is True
    assert result.portal_chain_verified is True
    assert result.portal_redactions["secret_redacted_count"] == 0
    assert result.portal_redactions["local_path_redacted_count"] >= 1
    assert len(observed) == 1
    assert "sample_user" not in observed[0]
    assert win_path not in observed[0]
    assert "<REDACTED_LOCAL_PATH>" in observed[0]


def test_hyper_squad_runner_429_triggers_aimd_backoff_and_retries() -> None:
    mod = _load_hyper_squad_module()
    tasks = [_make_mind_spec(idx, max_retries=3) for idx in range(12)]

    lock = threading.Lock()
    attempts: dict[str, int] = {}
    sleep_delays: list[float] = []

    def flaky_client(payload: dict[str, Any]) -> dict[str, Any]:
        key = json.dumps(payload.get("messages", []), sort_keys=True)
        with lock:
            count = attempts.get(key, 0)
            attempts[key] = count + 1
            should_429 = count == 0 and len(attempts) <= 4
        if should_429:
            raise _make_rate_limit_error(retry_after="0.05")
        return _make_completion_payload(
            content_obj={
                "confidence": 0.91,
                "disagreement": 0.05,
                "perturbation_delta": 0.01,
            },
            prompt_tokens=80,
            completion_tokens=20,
        )

    def record_sleep(delay_s: float) -> None:
        sleep_delays.append(float(delay_s))

    runner = mod.HyperSquadRunner(
        api_key=_synthetic_openrouter_secret(),
        daily_budget_usd=None,
        auto_provider_routing=True,
        max_retries=3,
    )
    result = runner.run(
        tasks,
        client_fn=flaky_client,
        sleep_fn=record_sleep,
        os_cpu_count=8,
        available_ram_mb=8192,
    )

    assert result.ok is True
    assert result.succeeded_minds == len(tasks)
    assert result.failed_minds == 0
    assert result.accounting.retries_429 >= 1
    assert result.backpressure_telemetry["rate_limit_events"] >= 1
    assert result.backpressure_telemetry["retry_after_total_s"] > 0.0
    assert any(d == pytest.approx(0.05) for d in sleep_delays)
    assert result.portal_chain_verified is True


# ---------------------------------------------------------------------------
# (d) Live entrypoint behavioral tests (RULE 3)
# ---------------------------------------------------------------------------


def test_openrouter_client_run_hyper_squad_entrypoint() -> None:
    tasks = [_make_mind_spec(idx) for idx in range(10)]

    def fake_client(payload: dict[str, Any]) -> dict[str, Any]:
        return _make_completion_payload(
            content_obj={
                "confidence": 0.95,
                "disagreement": 0.02,
                "perturbation_delta": 0.01,
            },
            prompt_tokens=50,
            completion_tokens=25,
        )

    client = OpenRouterClient(
        api_key=_synthetic_openrouter_secret(),
        allow_registry_fallback=False,
        cache_enabled=False,
        cache_path=None,
        daily_budget_usd="unlimited",
        auto_provider_routing=True,
    )
    result = client.run_hyper_squad(
        tasks,
        client_fn=fake_client,
        os_cpu_count=8,
        available_ram_mb=8192,
    )
    assert result.ok is True
    assert result.total_minds == 10
    assert result.succeeded_minds == 10
    assert result.accounting.uncapped is True
    assert result.portal_chain_verified is True
    assert result.outcome_counts["act"] == 10


def _seed_temp_repo(tmp_path: Path, organ_count: int = 15) -> Path:
    pkg_dir = tmp_path / "fractalpus"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text('"""Synthetic test package."""\n', encoding="utf-8")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger_lines: list[str] = []
    for idx in range(organ_count):
        mod_path = pkg_dir / f"organ_{idx:02d}.py"
        mod_path.write_text(
            f'"""Synthetic organ module {idx}."""\n\ndef run_organ_{idx:02d}() -> int:\n    return {idx}\n',
            encoding="utf-8",
        )
        ledger_lines.append(
            json.dumps(
                {
                    "organ": f"fractalpus/organ_{idx:02d}.py",
                    "status": "UNREALIZED_POTENTIAL",
                    "invoked": 0,
                }
            )
        )
    (ops_dir / "capability_ledger.jsonl").write_text(
        "\n".join(ledger_lines) + "\n",
        encoding="utf-8",
    )
    return tmp_path


def test_sweep_script_run_sweep_and_cli_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sweep_mod = _load_sweep_module()
    repo = _seed_temp_repo(tmp_path, organ_count=15)

    out_path = tmp_path / ".ops" / "sovereign" / "activation_map.json"
    requested_minds = 12
    summary = sweep_mod.run_sweep(
        repo_root=repo,
        minds=requested_minds,
        output=out_path,
        dry_run=True,
    )
    assert isinstance(summary, dict)
    assert out_path.is_file()

    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "DecisionContractV1"
    assert payload["provenance"] == "dry_run"
    assert payload["portal_chain_verified"] is True

    entries = payload["decision_contracts"]
    assert isinstance(entries, list)
    assert len(entries) == requested_minds
    for entry in entries:
        assert entry["schema_version"] == "DecisionContractV1"
        assert entry["provenance"] == "dry_run"
        assert entry["compost_eligible"] is False

    out_cli = tmp_path / ".ops" / "sovereign" / "activation_map_cli.json"
    exit_code = sweep_mod.main(
        [
            "--repo-root",
            str(repo),
            "--minds",
            "5",
            "--output",
            str(out_cli),
            "--dry-run",
        ]
    )
    assert exit_code == 0
    assert out_cli.is_file()

    stdout_text = capsys.readouterr().out.strip()
    cli_summary = json.loads(stdout_text)
    assert isinstance(cli_summary, dict)
    cli_payload = json.loads(out_cli.read_text(encoding="utf-8"))
    assert cli_payload["schema_version"] == "DecisionContractV1"
    assert cli_payload["provenance"] == "dry_run"
    assert cli_payload["portal_chain_verified"] is True


# ---------------------------------------------------------------------------
# (e) Anti-sandbagging invariant check across MG11 files
# ---------------------------------------------------------------------------


def test_mg11_files_have_zero_invented_parallel_caps() -> None:
    candidate_rel_paths = (
        "fractalpus/intel/openrouter_client.py",
        "fractalpus/intel/provider_router.py",
        "fractalpus/sovereign/hyper_squad_runner.py",
        "scripts/run_100mind_sovereign_sweep.py",
        "tests/test_mg11_1000way_squad_zero_spoon.py",
    )
    required_l2c_paths = (
        "scripts/run_100mind_sovereign_sweep.py",
        "tests/test_mg11_1000way_squad_zero_spoon.py",
    )
    for rel in required_l2c_paths:
        assert (REPO_ROOT / rel).is_file(), f"Required L2-C file missing: {rel}"

    existing_targets = [
        REPO_ROOT / rel
        for rel in candidate_rel_paths
        if (REPO_ROOT / rel).is_file()
    ]
    assert existing_targets

    ast_findings = scan_python_for_hard_cap_slop(
        REPO_ROOT,
        target_paths=existing_targets,
        config=_UNLIMITED_TOPOLOGY_CONFIG,
    )
    text_findings = detect_invented_parallel_caps(
        REPO_ROOT,
        target_paths=existing_targets,
        config=_UNLIMITED_TOPOLOGY_CONFIG,
    )
    cap_ast = [f for f in ast_findings if f.detector == DETECTOR_INVENTED_PARALLEL_CAP]
    cap_text = [f for f in text_findings if f.detector == DETECTOR_INVENTED_PARALLEL_CAP]

    assert cap_ast == [], f"Unexpected AST hard-cap findings: {cap_ast}"
    assert cap_text == [], f"Unexpected text invented-cap findings: {cap_text}"


# ---------------------------------------------------------------------------
# (f) Astra Pass-1 P1 Regression Tests
# ---------------------------------------------------------------------------


def test_p1_1_concurrent_openrouter_calls_cannot_overspend_daily_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = threading.Event()
    release = threading.Event()
    http_calls = 0
    calls_lock = threading.Lock()

    def slow_urlopen(req: urllib_request.Request, timeout: float = 30.0) -> _FakeHTTPResponse:
        nonlocal http_calls
        with calls_lock:
            http_calls += 1
        entered.set()
        release.wait(timeout=2.0)
        return _FakeHTTPResponse(
            _make_completion_payload(
                content_obj="ok",
                prompt_tokens=1,
                completion_tokens=256,
            )
        )

    monkeypatch.setattr(urllib_request, "urlopen", slow_urlopen)

    # Exact preflight estimate for a short prompt + 256 output tokens on deepseek-v4.1-1214.
    single_call_usd = float(
        estimate_openrouter_cost_usd(1, 256, model=OPENROUTER_DEEPSEEK_V41_1214_MODEL) or 0.0
    )
    client = OpenRouterClient(
        api_key=_synthetic_openrouter_secret(),
        allow_registry_fallback=False,
        cache_enabled=False,
        cache_path=None,
        daily_budget_usd=single_call_usd * 1.1,
        fail_open=True,
    )

    results: list[Any] = [None, None]

    def worker(slot: int) -> None:
        results[slot] = client.ask_text("hi", use_cache=False)

    t1 = threading.Thread(target=worker, args=(0,))
    t2 = threading.Thread(target=worker, args=(1,))
    t1.start()
    assert entered.wait(timeout=2.0)
    t2.start()
    t2.join(timeout=2.0)
    release.set()
    t1.join(timeout=2.0)

    assert not t1.is_alive() and not t2.is_alive()
    ok_results = [r for r in results if r is not None and r.ok]
    err_results = [r for r in results if r is not None and not r.ok]
    assert len(ok_results) == 1
    assert len(err_results) == 1
    assert err_results[0].error is not None
    assert err_results[0].error.startswith("daily_budget_exceeded:")
    assert http_calls == 1
    assert client.usage_summary()["total_spent_usd"] <= single_call_usd * 1.1


def test_p1_2_run_hyper_squad_shares_budget_ledger_and_respects_auto_provider_routing_false(
    tmp_path: Path,
) -> None:
    ledger = BudgetLedger(tmp_path / "budget.sqlite", default_cap_usd=1.0)

    observed_payloads: list[dict[str, Any]] = []

    def fake_client(payload: dict[str, Any]) -> dict[str, Any]:
        observed_payloads.append(payload)
        return _make_completion_payload(
            content_obj={
                "confidence": 0.95,
                "disagreement": 0.02,
                "perturbation_delta": 0.01,
            },
            prompt_tokens=200,
            completion_tokens=256,
        )

    # Allow 1 squad call (~0.0000296 USD) but block a second squad call.
    one_call_usd = float(
        estimate_openrouter_cost_usd(200, 256, model=OPENROUTER_DEEPSEEK_V41_1214_MODEL) or 0.0
    )
    client = OpenRouterClient(
        api_key=_synthetic_openrouter_secret(),
        allow_registry_fallback=False,
        cache_enabled=False,
        cache_path=None,
        budget_ledger=ledger,
        budget_scope="test_scope",
        daily_budget_usd=one_call_usd * 1.2,
        auto_provider_routing=False,
    )

    first = client.run_hyper_squad(
        [_make_mind_spec(0)],
        client_fn=fake_client,
        os_cpu_count=4,
        available_ram_mb=4096,
    )
    assert first.ok is True
    assert first.succeeded_minds == 1

    # Explicit auto_provider_routing=False must be respected (allow_fallbacks=False).
    assert len(observed_payloads) == 1
    assert observed_payloads[0]["provider"]["allow_fallbacks"] is False

    # Client usage_summary and BudgetLedger must both reflect the squad spend.
    summary = client.usage_summary()
    assert summary["total_requests"] == 1
    assert summary["total_input_tokens"] == 200
    assert summary["total_output_tokens"] == 256
    assert summary["total_spent_usd"] == pytest.approx(one_call_usd)
    ledger_snap = ledger.snapshot("test_scope")
    assert ledger_snap.spent_usd == pytest.approx(one_call_usd)

    # Second successive squad call must be blocked by the shared daily budget.
    second = client.run_hyper_squad(
        [_make_mind_spec(1)],
        client_fn=fake_client,
        os_cpu_count=4,
        available_ram_mb=4096,
    )
    assert second.ok is False
    assert second.succeeded_minds == 0
    assert second.failed_minds == 1
    assert second.receipts[0].error is not None
    assert "daily_budget_exceeded" in second.receipts[0].error
    assert len(observed_payloads) == 1


def test_p1_3_invalid_task_input_raises_with_zero_sibling_tasks_executed() -> None:
    mod = _load_hyper_squad_module()
    started = 0

    async def tracking_client(payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal started
        started += 1
        await asyncio.sleep(0.01)
        return _make_completion_payload(
            content_obj={"confidence": 0.9, "disagreement": 0.05, "perturbation_delta": 0.02}
        )

    runner = mod.HyperSquadRunner(
        api_key=_synthetic_openrouter_secret(),
        daily_budget_usd=None,
        auto_provider_routing=True,
    )
    tasks: list[Any] = [
        _make_mind_spec(0),
        {"context_slice": "bad", "max_turns": 0},  # anti-spoon-exempt: invalid-input ValueError fixture
        _make_mind_spec(2),
    ]

    async def _run_and_settle() -> None:
        with pytest.raises(ValueError):
            await runner.run_async(
                tasks,
                client_fn=tracking_client,
                os_cpu_count=4,
                available_ram_mb=4096,
            )
        await asyncio.sleep(0.03)

    asyncio.run(_run_and_settle())
    assert started == 0


def test_p1_4_error_only_response_rejected_and_terminal_429_recorded() -> None:
    mod = _load_hyper_squad_module()

    def error_only_client(payload: dict[str, Any]) -> dict[str, Any]:
        return {"error": {"message": "upstream failure"}}

    runner = mod.HyperSquadRunner(
        api_key=_synthetic_openrouter_secret(),
        daily_budget_usd=None,
        auto_provider_routing=True,
        max_retries=0,
    )
    err_result = runner.run(
        [_make_mind_spec(0, output_schema=None, max_retries=0)],
        client_fn=error_only_client,
        os_cpu_count=4,
        available_ram_mb=4096,
    )
    assert err_result.ok is False
    assert err_result.succeeded_minds == 0
    assert err_result.failed_minds == 1
    assert err_result.receipts[0].ok is False
    assert err_result.receipts[0].output is None
    assert err_result.receipts[0].error is not None
    assert err_result.receipts[0].error.startswith("provider_error:")

    # Terminal 429 with max_retries=0 must record rate_limit_events >= 1 and close error stream.
    created_fps: list[io.BytesIO] = []

    def terminal_429_client(payload: dict[str, Any]) -> dict[str, Any]:
        err = _make_rate_limit_error(retry_after="0.01")
        assert isinstance(err.fp, io.BytesIO)
        created_fps.append(err.fp)
        raise err

    rl_result = runner.run(
        [_make_mind_spec(1, output_schema=None, max_retries=0)],
        client_fn=terminal_429_client,
        os_cpu_count=4,
        available_ram_mb=4096,
    )
    assert rl_result.ok is False
    assert rl_result.failed_minds == 1
    assert rl_result.backpressure_telemetry["rate_limit_events"] >= 1
    assert len(created_fps) == 1
    assert created_fps[0].closed is True
