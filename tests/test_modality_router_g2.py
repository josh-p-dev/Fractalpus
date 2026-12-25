"""Comprehensive unit tests for Epic G-2 ModalityRouter & SkillCompiler/Executor.

Pure pytest + Python stdlib only. No network calls or live LLM invocations.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.modality_router import (
    DEFAULT_MODALITY_BUDGETS,
    DEFAULT_MODALITY_ORDER,
    ModalityAttemptResult,
    ModalityBudget,
    ModalityOutcome,
    ModalityRouteReceipt,
    ModalityRouteRequest,
    ModalityRouter,
    ModalityRoutingError,
    ModalityTier,
)
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    CompiledSkillManifest,
    InputParamSpec,
    SkillCompiler,
    SkillCondition,
    SkillExecutionReceipt,
    SkillExecutor,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeClock:
    """Deterministic monotonically advancing clock (seconds)."""

    def __init__(self, start: float = 0.0, step_s: float = 0.0) -> None:
        self._now = float(start)
        self._step_s = float(step_s)

    def advance(self, seconds: float) -> None:
        self._now += float(seconds)

    def __call__(self) -> float:
        value = self._now
        self._now += self._step_s
        return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _make_verified_receipt(
    *,
    verified: Any = True,
    exit_code: Any = 0,
    assertions_passed: Any = 3,
    assertions_total: Any = 3,
    abstained: Any = False,
    receipt_hash: str = "abc123",
) -> VerificationReceipt:
    return VerificationReceipt(
        verified=verified,
        exit_code=exit_code,
        assertions_passed=assertions_passed,
        assertions_total=assertions_total,
        abstained=abstained,
        receipt_hash=receipt_hash,
    )


def _make_trajectory(
    trajectory_id: str,
    workflow_name: str = "deploy_service",
    inputs: dict[str, Any] | None = None,
    steps: list[TrajectoryStep] | None = None,
    outputs: dict[str, Any] | None = None,
    verification: VerificationReceipt | None = None,
    total_latency_ms: float = 1200.0,
    total_tokens: int = 850,
) -> WorkflowTrajectory:
    return WorkflowTrajectory(
        trajectory_id=trajectory_id,
        workflow_name=workflow_name,
        inputs=inputs if inputs is not None else {"service": "auth", "replicas": 2},
        steps=steps
        if steps is not None
        else [
            TrajectoryStep(
                step_index=0,
                modality="cli_api",
                action="validate_manifest",
                params={"service": "auth", "env": "prod"},
                expected_exit_code=0,
                latency_ms=400.0,
                tokens_used=250,
            ),
            TrajectoryStep(
                step_index=1,
                modality="cli_api",
                action="scale_deployment",
                params={"service": "auth", "replicas": 2},
                expected_exit_code=0,
                latency_ms=800.0,
                tokens_used=600,
            ),
        ],
        outputs=outputs if outputs is not None else {"status": "ok", "service": "auth"},
        verification=verification if verification is not None else _make_verified_receipt(),
        source_tier="system2_llm",
        total_latency_ms=total_latency_ms,
        total_tokens=total_tokens,
        timestamp_utc="2026-12-20T09:00:00Z",
    )


def _write_wal_jsonl(path: Path, trajectories: list[WorkflowTrajectory], include_blanks: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for idx, traj in enumerate(trajectories):
        if include_blanks and idx == 1:
            lines.append("")
            lines.append("   ")
        lines.append(json.dumps(traj.to_dict()))
    if include_blanks:
        lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Full Escalation Chain (ModalityRouter)
# ---------------------------------------------------------------------------


class TestModalityRouterEscalation:
    def test_default_order_and_budget_progression(self) -> None:
        assert DEFAULT_MODALITY_ORDER == (
            ModalityTier.CLI_API,
            ModalityTier.BROWSER_DOM_UIA,
            ModalityTier.CUL_DIRTY_TILE_VISION,
            ModalityTier.SYSTEM2_LLM,
        )
        latencies = [DEFAULT_MODALITY_BUDGETS[t].max_latency_ms for t in DEFAULT_MODALITY_ORDER]
        costs = [DEFAULT_MODALITY_BUDGETS[t].max_cost_units for t in DEFAULT_MODALITY_ORDER]
        assert latencies == sorted(latencies)
        assert costs == sorted(costs)
        assert latencies[0] < latencies[1] < latencies[2] < latencies[3]
        assert costs[0] < costs[1] < costs[2] < costs[3]

    def test_full_escalation_chain_to_system2_llm_and_receipt_log(self, tmp_path: Path) -> None:
        call_order: list[ModalityTier] = []
        clock = _FakeClock()

        def make_decliner(tier: ModalityTier, latency_ms: float, cost: float, reason: str):
            def _adapter(_req: ModalityRouteRequest) -> ModalityAttemptResult:
                call_order.append(tier)
                clock.advance(latency_ms / 1000.0)
                return ModalityAttemptResult(
                    tier=tier,
                    outcome=ModalityOutcome.DECLINED,
                    reason=reason,
                    latency_ms=latency_ms,
                    cost_units=cost,
                )

            return _adapter

        def system2_adapter(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            call_order.append(ModalityTier.SYSTEM2_LLM)
            clock.advance(0.12)
            return ModalityAttemptResult(
                tier=ModalityTier.SYSTEM2_LLM,
                outcome=ModalityOutcome.SUCCESS,
                payload={"answer": "resolved_by_s2", "ok": True},
                reason="solved via reasoning",
                latency_ms=120.0,
                cost_units=45.0,
            )

        receipt_path = tmp_path / "nested" / "receipts" / "router.jsonl"
        router = ModalityRouter(
            adapters={
                ModalityTier.SYSTEM2_LLM: system2_adapter,
                ModalityTier.CUL_DIRTY_TILE_VISION: make_decliner(
                    ModalityTier.CUL_DIRTY_TILE_VISION, 15.0, 5.0, "no dirty tile match"
                ),
                ModalityTier.BROWSER_DOM_UIA: make_decliner(
                    ModalityTier.BROWSER_DOM_UIA, 8.0, 2.0, "dom element absent"
                ),
                ModalityTier.CLI_API: make_decliner(
                    ModalityTier.CLI_API, 1.0, 0.5, "no cli endpoint"
                ),
            },
            receipt_log_path=receipt_path,
            clock=clock,
        )

        req = ModalityRouteRequest(task_id="t-full", action="open_settings", params={"tab": "net"})
        receipt = router.route(req)

        assert call_order == list(DEFAULT_MODALITY_ORDER)
        assert isinstance(receipt, ModalityRouteReceipt)
        assert receipt.success is True
        assert receipt.modality_selected == ModalityTier.SYSTEM2_LLM.value
        assert receipt.hit_or_miss == "fallback_hit"
        assert receipt.fallback_to_system2 is True
        assert receipt.payload == {"answer": "resolved_by_s2", "ok": True}
        assert receipt.cost_units == pytest.approx(0.5 + 2.0 + 5.0 + 45.0)
        assert receipt.latency_ms == pytest.approx(1.0 + 8.0 + 15.0 + 120.0)
        assert len(receipt.escalation_chain) == len(DEFAULT_MODALITY_ORDER)
        assert [s["tier"] for s in receipt.escalation_chain] == [t.value for t in DEFAULT_MODALITY_ORDER]
        assert [s["outcome"] for s in receipt.escalation_chain] == [
            "declined",
            "declined",
            "declined",
            "success",
        ]
        assert len(receipt.errors) == len(DEFAULT_MODALITY_ORDER) - 1
        assert "cli_api:declined:no cli endpoint" in receipt.escalation_reason
        assert "browser_dom_uia:declined:dom element absent" in receipt.escalation_reason
        assert "cul_dirty_tile_vision:declined:no dirty tile match" in receipt.escalation_reason

        assert receipt_path.exists()
        logged = _read_jsonl(receipt_path)
        assert len(logged) == 1
        assert logged[0] == receipt.to_dict()

    @pytest.mark.parametrize(
        "hit_tier",
        [
            ModalityTier.CLI_API,
            ModalityTier.BROWSER_DOM_UIA,
            ModalityTier.CUL_DIRTY_TILE_VISION,
        ],
    )
    def test_direct_hits_stop_escalation_early(self, hit_tier: ModalityTier) -> None:
        called: list[ModalityTier] = []
        hit_idx = DEFAULT_MODALITY_ORDER.index(hit_tier)
        adapters = {}
        for idx, tier in enumerate(DEFAULT_MODALITY_ORDER):
            def _make(t: ModalityTier, i: int):
                def _adapter(_req: ModalityRouteRequest) -> ModalityAttemptResult:
                    called.append(t)
                    if i < hit_idx:
                        return ModalityAttemptResult(
                            tier=t,
                            outcome=ModalityOutcome.DECLINED,
                            reason=f"skip_{t.value}",
                            latency_ms=1.0,
                            cost_units=0.25,
                        )
                    return ModalityAttemptResult(
                        tier=t,
                        outcome=ModalityOutcome.SUCCESS,
                        payload={"handled_by": t.value},
                        latency_ms=2.0,
                        cost_units=0.5,
                    )

                return _adapter

            adapters[tier] = _make(tier, idx)

        router = ModalityRouter(adapters=adapters, clock=_FakeClock())
        receipt = router.route(ModalityRouteRequest(task_id=f"t-{hit_tier.value}", action="act"))

        assert called == list(DEFAULT_MODALITY_ORDER[: hit_idx + 1])
        assert receipt.success is True
        assert receipt.modality_selected == hit_tier.value
        assert receipt.hit_or_miss == "hit"
        assert receipt.fallback_to_system2 is False
        assert receipt.payload == {"handled_by": hit_tier.value}
        assert len(receipt.escalation_chain) == hit_idx + 1
        assert len(receipt.errors) == hit_idx
        if hit_idx == 0:
            assert receipt.escalation_reason == ""
        else:
            assert receipt.escalation_reason != ""


# ---------------------------------------------------------------------------
# 2. No-Silent-Failure Tests (ModalityRouter)
# ---------------------------------------------------------------------------


class TestModalityRouterNoSilentFailure:
    def test_adapter_exception_recorded_and_escalated(self) -> None:
        def boom(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            raise RuntimeError("cli crashed hard")

        def ok_dom(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            return ModalityAttemptResult(
                tier=ModalityTier.BROWSER_DOM_UIA,
                outcome=ModalityOutcome.SUCCESS,
                payload={"via": "dom"},
                latency_ms=5.0,
                cost_units=1.0,
            )

        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: boom,
                ModalityTier.BROWSER_DOM_UIA: ok_dom,
            },
            clock=_FakeClock(),
        )
        receipt = router.route(ModalityRouteRequest(task_id="t-exc", action="run"))

        assert receipt.success is True
        assert receipt.modality_selected == ModalityTier.BROWSER_DOM_UIA.value
        first = receipt.escalation_chain[0]
        assert first["tier"] == "cli_api"
        assert first["outcome"] == "error"
        assert first["error_type"] == "RuntimeError"
        assert "cli crashed hard" in (first["error_message"] or "")
        assert first["reason"]

    @pytest.mark.parametrize(
        "bad_return",
        [
            None,
            {"tier": "cli_api", "outcome": "success"},
            "not-a-result",
            ModalityAttemptResult(tier=ModalityTier.BROWSER_DOM_UIA, outcome=ModalityOutcome.SUCCESS),
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome="success"),  # type: ignore[arg-type]
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome=ModalityOutcome.SUCCESS, latency_ms=-1.0),
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome=ModalityOutcome.SUCCESS, latency_ms=math.nan),
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome=ModalityOutcome.SUCCESS, latency_ms=True),  # type: ignore[arg-type]
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome=ModalityOutcome.SUCCESS, cost_units=-0.1),
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome=ModalityOutcome.SUCCESS, cost_units=math.inf),
            ModalityAttemptResult(tier=ModalityTier.CLI_API, outcome=ModalityOutcome.SUCCESS, cost_units=False),  # type: ignore[arg-type]
            ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS,
                payload=["not", "a", "dict"],  # type: ignore[arg-type]
            ),
        ],
    )
    def test_malformed_adapter_returns_never_silently_accepted(self, bad_return: Any) -> None:
        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: lambda _req: bad_return,
                ModalityTier.BROWSER_DOM_UIA: lambda _req: ModalityAttemptResult(
                    tier=ModalityTier.BROWSER_DOM_UIA,
                    outcome=ModalityOutcome.SUCCESS,
                    payload={"recovered": True},
                ),
            },
            clock=_FakeClock(),
        )
        receipt = router.route(ModalityRouteRequest(task_id="t-bad", action="check"))

        assert receipt.success is True
        assert receipt.modality_selected == ModalityTier.BROWSER_DOM_UIA.value
        assert len(receipt.errors) == 1
        err = receipt.errors[0]
        assert err["tier"] == "cli_api"
        assert err["outcome"] == "error"
        assert err["error_type"] in {"MalformedAdapterResult", "TierMismatchError"}
        assert err["reason"]

    def test_disabled_and_unregistered_tiers_explicitly_recorded(self) -> None:
        router = ModalityRouter(
            budgets={
                ModalityTier.CLI_API: ModalityBudget(max_latency_ms=5.0, max_cost_units=1.0, enabled=False),
            },
            adapters={
                ModalityTier.CLI_API: lambda _req: (_ for _ in ()).throw(AssertionError("should not run")),
                ModalityTier.SYSTEM2_LLM: lambda _req: ModalityAttemptResult(
                    tier=ModalityTier.SYSTEM2_LLM,
                    outcome=ModalityOutcome.SUCCESS,
                    payload={"ok": True},
                ),
            },
            clock=_FakeClock(),
        )
        receipt = router.route(ModalityRouteRequest(task_id="t-skip", action="go"))

        assert receipt.success is True
        assert receipt.modality_selected == "system2_llm"
        outcomes = [(s["tier"], s["outcome"]) for s in receipt.escalation_chain]
        assert outcomes == [
            ("cli_api", "disabled"),
            ("browser_dom_uia", "unregistered"),
            ("cul_dirty_tile_vision", "unregistered"),
            ("system2_llm", "success"),
        ]

    def test_per_tier_latency_and_cost_budget_violations(self) -> None:
        clock = _FakeClock()

        def slow_via_clock(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            clock.advance(0.010)  # 10ms > 5ms CLI budget
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS,
                payload={"too": "slow"},
                latency_ms=0.5,
                cost_units=0.1,
            )

        def expensive_dom(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            return ModalityAttemptResult(
                tier=ModalityTier.BROWSER_DOM_UIA,
                outcome=ModalityOutcome.SUCCESS,
                payload={"too": "expensive"},
                latency_ms=1.0,
                cost_units=15.0,  # > 10.0 DOM budget
            )

        def slow_via_reported(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            return ModalityAttemptResult(
                tier=ModalityTier.CUL_DIRTY_TILE_VISION,
                outcome=ModalityOutcome.SUCCESS,
                payload={"reported": "slow"},
                latency_ms=300.0,  # > 250.0 vision budget
                cost_units=10.0,
            )

        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: slow_via_clock,
                ModalityTier.BROWSER_DOM_UIA: expensive_dom,
                ModalityTier.CUL_DIRTY_TILE_VISION: slow_via_reported,
            },
            clock=clock,
        )
        receipt = router.route(ModalityRouteRequest(task_id="t-budget", action="run"))

        assert receipt.success is False
        assert receipt.hit_or_miss == "miss"
        assert receipt.fallback_to_system2 is False
        assert [(s["tier"], s["outcome"]) for s in receipt.escalation_chain] == [
            ("cli_api", "budget_exceeded"),
            ("browser_dom_uia", "budget_exceeded"),
            ("cul_dirty_tile_vision", "budget_exceeded"),
            ("system2_llm", "unregistered"),
        ]
        assert "exceeded budget" in receipt.escalation_chain[0]["reason"]
        assert "exceeded budget" in receipt.escalation_chain[1]["reason"]
        assert "exceeded budget" in receipt.escalation_chain[2]["reason"]

    def test_max_total_cost_units_zero_and_cumulative_overrun(self) -> None:
        invoked: list[ModalityTier] = []

        def adapter(tier: ModalityTier, cost: float, outcome: ModalityOutcome):
            def _fn(_req: ModalityRouteRequest) -> ModalityAttemptResult:
                invoked.append(tier)
                return ModalityAttemptResult(
                    tier=tier,
                    outcome=outcome,
                    payload={"ok": True} if outcome == ModalityOutcome.SUCCESS else None,
                    cost_units=cost,
                )

            return _fn

        # Case 1: max_total_cost_units = 0.0 prevents any adapter invocation
        router_zero = ModalityRouter(
            adapters={ModalityTier.CLI_API: adapter(ModalityTier.CLI_API, 0.5, ModalityOutcome.SUCCESS)},
            clock=_FakeClock(),
        )
        receipt_zero = router_zero.route(
            ModalityRouteRequest(task_id="t-zero", action="run", max_total_cost_units=0.0)
        )
        assert invoked == []
        assert receipt_zero.success is False
        assert receipt_zero.escalation_chain[0]["outcome"] == "budget_exceeded"
        assert "already reached max_total_cost_units" in receipt_zero.escalation_chain[0]["reason"]

        # Case 2: cumulative overrun after tier 2 prevents invoking tier 3
        router_cum = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: adapter(ModalityTier.CLI_API, 1.0, ModalityOutcome.DECLINED),
                ModalityTier.BROWSER_DOM_UIA: adapter(ModalityTier.BROWSER_DOM_UIA, 3.0, ModalityOutcome.SUCCESS),
                ModalityTier.CUL_DIRTY_TILE_VISION: adapter(
                    ModalityTier.CUL_DIRTY_TILE_VISION, 1.0, ModalityOutcome.SUCCESS
                ),
            },
            clock=_FakeClock(),
        )
        receipt_cum = router_cum.route(
            ModalityRouteRequest(task_id="t-cum", action="run", max_total_cost_units=2.5)
        )
        assert invoked == [ModalityTier.CLI_API, ModalityTier.BROWSER_DOM_UIA]
        assert receipt_cum.success is False
        assert receipt_cum.cost_units == pytest.approx(4.0)
        assert receipt_cum.escalation_chain[1]["outcome"] == "budget_exceeded"
        assert "cumulative cost 4.0 exceeded max_total_cost_units 2.5" in receipt_cum.escalation_chain[1]["reason"]
        assert receipt_cum.escalation_chain[2]["outcome"] == "budget_exceeded"

    def test_allow_system2_fallback_false_disallows_system2(self) -> None:
        s2_called = False

        def s2(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            nonlocal s2_called
            s2_called = True
            return ModalityAttemptResult(tier=ModalityTier.SYSTEM2_LLM, outcome=ModalityOutcome.SUCCESS)

        router = ModalityRouter(adapters={ModalityTier.SYSTEM2_LLM: s2}, clock=_FakeClock())
        receipt = router.route(
            ModalityRouteRequest(task_id="t-nos2", action="run", allow_system2_fallback=False)
        )

        assert s2_called is False
        assert receipt.success is False
        assert receipt.hit_or_miss == "miss"
        assert receipt.fallback_to_system2 is False
        s2_step = receipt.escalation_chain[-1]
        assert s2_step["tier"] == "system2_llm"
        assert s2_step["outcome"] == "disabled"
        assert s2_step["reason"] == "system2_fallback_disallowed_by_request"

    def test_route_or_raise_returns_receipt_on_hit_and_raises_on_miss(self) -> None:
        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: lambda req: ModalityAttemptResult(
                    tier=ModalityTier.CLI_API,
                    outcome=ModalityOutcome.SUCCESS if req.action == "ok" else ModalityOutcome.DECLINED,
                    payload={"ok": True},
                    reason="declined for test" if req.action != "ok" else "ok",
                )
            },
            clock=_FakeClock(),
        )
        ok_receipt = router.route_or_raise(ModalityRouteRequest(task_id="t-1", action="ok"))
        assert ok_receipt.success is True

        with pytest.raises(ModalityRoutingError, match="declined for test"):
            router.route_or_raise(ModalityRouteRequest(task_id="t-2", action="fail"))

    def test_route_or_raise_records_economy_outcome_once(self) -> None:
        recorded: list[dict[str, Any]] = []

        class _FakeEconomy:
            def record_outcome(
                self,
                task_ctx: dict[str, Any],
                *,
                arm_id: str,
                quality: float,
                cost_units: float,
            ) -> None:
                recorded.append(
                    {
                        "task_ctx": task_ctx,
                        "arm_id": arm_id,
                        "quality": quality,
                        "cost_units": cost_units,
                    }
                )

        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: lambda _req: ModalityAttemptResult(
                    tier=ModalityTier.CLI_API,
                    outcome=ModalityOutcome.SUCCESS,
                    payload={"ok": True},
                    latency_ms=1.0,
                    cost_units=0.25,
                )
            },
            clock=_FakeClock(),
            economy=_FakeEconomy(),  # type: ignore[arg-type]
        )
        receipt = router.route_or_raise(
            ModalityRouteRequest(task_id="t-econ-once", action="run", metadata={"k": "v"})
        )
        assert receipt.success is True
        assert len(recorded) == 1
        assert recorded[0]["task_ctx"]["task_id"] == "t-econ-once"
        assert recorded[0]["arm_id"] == "local_jev_rule"
        assert recorded[0]["quality"] == 1.0
        assert recorded[0]["cost_units"] == pytest.approx(0.25)

    def test_validation_errors(self) -> None:
        for bad_num in (-1, math.nan, math.inf, True, "5"):
            with pytest.raises(ValueError):
                ModalityBudget(max_latency_ms=bad_num, max_cost_units=1.0)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                ModalityBudget(max_latency_ms=1.0, max_cost_units=bad_num)  # type: ignore[arg-type]

        with pytest.raises(ValueError):
            ModalityBudget(max_latency_ms=1.0, max_cost_units=1.0, enabled=1)  # type: ignore[arg-type]

        with pytest.raises(TypeError):
            ModalityRouter(clock="not_callable")  # type: ignore[arg-type]

        router = ModalityRouter()
        with pytest.raises(TypeError):
            router.register_adapter("cli_api", lambda r: r)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            router.register_adapter(ModalityTier.CLI_API, "not_callable")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            router.set_budget("cli_api", ModalityBudget(1.0, 1.0))  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            router.set_budget(ModalityTier.CLI_API, {"max_latency_ms": 1.0})  # type: ignore[arg-type]

        for bad_cost in (-0.5, math.nan, True, "1.0"):
            with pytest.raises(ValueError):
                router.route(
                    ModalityRouteRequest(
                        task_id="t-bad-cost",
                        action="run",
                        max_total_cost_units=bad_cost,  # type: ignore[arg-type]
                    )
                )


# ---------------------------------------------------------------------------
# 3. WAL Ingestion & Deterministic Compilation (SkillCompiler)
# ---------------------------------------------------------------------------


class TestSkillCompilerIngestionAndCompilation:
    def test_invalid_min_verified_runs_raises_value_error(self) -> None:
        for bad in (0, 1, -3, True, False, 2.5, "2"):
            with pytest.raises(ValueError):
                SkillCompiler(min_verified_runs=bad)  # type: ignore[arg-type]

    def test_ingest_wal_jsonl_with_blanks_and_compile_from_wal(self, tmp_path: Path) -> None:
        t1 = _make_trajectory("tr-1", workflow_name="zeta", inputs={"service": "api", "replicas": 2})
        t1.steps[0].params = {"service": "api", "env": "prod"}
        t1.steps[1].params = {"service": "api", "replicas": 2}
        t2 = _make_trajectory("tr-2", workflow_name="zeta", inputs={"service": "web", "replicas": 4})
        t2.steps[0].params = {"service": "web", "env": "prod"}
        t2.steps[1].params = {"service": "web", "replicas": 4}

        a1 = _make_trajectory("a-1", workflow_name="alpha", inputs={"target": "db"})
        a1.steps = [TrajectoryStep(0, "cli_api", "ping", {"host": "db"})]
        a2 = _make_trajectory("a-2", workflow_name="alpha", inputs={"target": "cache"})
        a2.steps = [TrajectoryStep(0, "cli_api", "ping", {"host": "cache"})]

        wal_path = _write_wal_jsonl(tmp_path / "wal.jsonl", [t1, t2, a1, a2], include_blanks=True)
        compiler = SkillCompiler(min_verified_runs=2)

        ingested = compiler.ingest_wal_jsonl(wal_path)
        assert [t.trajectory_id for t in ingested] == ["tr-1", "tr-2", "a-1", "a-2"]

        manifests = compiler.compile_from_wal(wal_path, version="2.0.0")
        assert [m.workflow_name for m in manifests] == ["alpha", "zeta"]
        assert manifests[0].steps[0].params == {"host": "{{target}}"}
        assert manifests[1].steps[0].params == {"env": "prod", "service": "{{service}}"}
        assert manifests[1].steps[1].params == {"replicas": "{{replicas}}", "service": "{{service}}"}
        assert manifests[1].skill_id == "zeta-v2-0-0"

    def test_ingest_wal_malformed_json_and_non_dict_line(self, tmp_path: Path) -> None:
        bad_json = tmp_path / "bad.jsonl"
        bad_json.write_text("{not json}\n", encoding="utf-8")
        compiler = SkillCompiler()
        with pytest.raises(ValueError, match="Malformed JSON"):
            compiler.ingest_wal_jsonl(bad_json)

        non_dict = tmp_path / "list.jsonl"
        non_dict.write_text("[1, 2, 3]\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Expected JSON object"):
            compiler.ingest_wal_jsonl(non_dict)

    def test_parameterization_types_interpolation_and_nested(self) -> None:
        t1 = _make_trajectory(
            "p-1",
            workflow_name="param_demo",
            inputs={
                "count": 3,
                "enabled": True,
                "tags": ["a", "b"],
                "eq_list": ["x1", "x2"],
                "meta": {"owner": "ops"},
                "env": "staging",
                "svc": "billing",
            },
            steps=[
                TrajectoryStep(
                    0,
                    "cli_api",
                    "apply",
                    params={
                        "full_int": 3,
                        "full_bool": True,
                        "full_list": ["a", "b"],
                        "full_eq_list": ["x1", "x2"],
                        "full_dict": {"owner": "ops"},
                        "single_interp": "https://billing.example.com/status",
                        "multi_interp": "deploy billing to staging",
                        "nested": {"cfg": {"n": 3, "flag": True}, "items": ["x", 3]},
                    },
                )
            ],
        )
        t2 = _make_trajectory(
            "p-2",
            workflow_name="param_demo",
            inputs={
                "count": 7,
                "enabled": False,
                "tags": ["c"],
                "eq_list": ["y1", "y2"],
                "meta": {"owner": "sec"},
                "env": "prod",
                "svc": "orders",
            },
            steps=[
                TrajectoryStep(
                    0,
                    "cli_api",
                    "apply",
                    params={
                        "full_int": 7,
                        "full_bool": False,
                        "full_list": ["c"],
                        "full_eq_list": ["y1", "y2"],
                        "full_dict": {"owner": "sec"},
                        "single_interp": "https://orders.example.com/status",
                        "multi_interp": "deploy orders to prod",
                        "nested": {"cfg": {"n": 7, "flag": False}, "items": ["x", 7]},
                    },
                )
            ],
        )

        manifest = SkillCompiler().compile_workflow("param_demo", [t1, t2])
        params = manifest.steps[0].params
        assert params["full_int"] == "{{count}}"
        assert params["full_bool"] == "{{enabled}}"
        assert params["full_list"] == "{{tags}}"
        assert params["full_eq_list"] == "{{eq_list}}"
        assert params["full_dict"] == "{{meta}}"
        assert params["single_interp"] == "https://{{svc}}.example.com/status"
        assert params["multi_interp"] == "deploy {{svc}} to {{env}}"
        assert params["nested"] == {
            "cfg": {"n": "{{count}}", "flag": "{{enabled}}"},
            "items": ["x", "{{count}}"],
        }

        schema_by_name = {s.name: s for s in manifest.input_schema}
        assert schema_by_name["count"].param_type == "int"
        assert schema_by_name["enabled"].param_type == "bool"
        assert schema_by_name["tags"].param_type == "list"
        assert schema_by_name["eq_list"].param_type == "list"
        assert schema_by_name["meta"].param_type == "dict"

    def test_strict_bool_vs_int_and_numeric_schema_inference(self) -> None:
        compiler = SkillCompiler()

        # bool vs int must NOT collapse
        t_bool = _make_trajectory("b-1", inputs={"flag": True})
        t_int = _make_trajectory("b-2", inputs={"flag": 1})
        with pytest.raises(CompilationGateError, match="incompatible"):
            compiler.compile_workflow("deploy_service", [t_bool, t_int])

        t_false = _make_trajectory("b-3", inputs={"flag": False})
        t_zero = _make_trajectory("b-4", inputs={"flag": 0})
        with pytest.raises(CompilationGateError, match="incompatible"):
            compiler.compile_workflow("deploy_service", [t_false, t_zero])

        # None input unsupported
        t_none1 = _make_trajectory("n-1", inputs={"x": None})
        t_none2 = _make_trajectory("n-2", inputs={"x": None})
        with pytest.raises(CompilationGateError, match="incompatible"):
            compiler.compile_workflow("deploy_service", [t_none1, t_none2])

        # int + float -> float, and optional param detection
        t_i = _make_trajectory("f-1", inputs={"ratio": 1, "note": "first"})
        t_f = _make_trajectory("f-2", inputs={"ratio": 1.5})
        manifest = compiler.compile_workflow("deploy_service", [t_i, t_f])
        schema = {s.name: s for s in manifest.input_schema}
        assert schema["ratio"].param_type == "float"
        assert schema["ratio"].required is True
        assert schema["note"].param_type == "str"
        assert schema["note"].required is False

    def test_sha256_determinism_conditions_and_save_load_roundtrip(self, tmp_path: Path) -> None:
        t1 = _make_trajectory("d-1", inputs={"service": "auth", "replicas": 2})
        t2 = _make_trajectory("d-2", inputs={"service": "auth", "replicas": 3})
        t2.steps[1].params = {"service": "auth", "replicas": 3}

        pre = [SkillCondition("svc_non_empty", "inputs.service", "non_empty")]
        post = [SkillCondition("status_ok", "outputs.status", "equals", "ok")]

        compiler = SkillCompiler()
        m1 = compiler.compile_workflow("deploy_service", [t1, t2], preconditions=pre, postconditions=post)
        m2 = compiler.compile_workflow("deploy_service", [t1, t2], preconditions=pre, postconditions=post)
        m3 = compiler.compile_workflow("deploy_service", [t1, t2], preconditions=pre, postconditions=post, version="1.0.1")

        assert len(m1.manifest_sha256) == 64
        assert m1.manifest_sha256 == m2.manifest_sha256
        assert m1.manifest_sha256 != m3.manifest_sha256
        assert m1.preconditions == pre
        assert m1.postconditions == post

        m1.disable(reason="canary regression")
        path = tmp_path / "manifests" / "deploy.json"
        m1.save(path)
        loaded = CompiledSkillManifest.load(path)

        assert loaded.to_dict() == m1.to_dict()
        assert loaded.manifest_sha256 == m1.manifest_sha256
        assert loaded.input_schema == m1.input_schema
        assert loaded.preconditions == pre
        assert loaded.postconditions == post
        assert loaded.enabled is True
        assert loaded.rollback_disabled is True
        assert loaded.rollback_reason == "canary regression"


# ---------------------------------------------------------------------------
# 4. Verification Gate Rejection Tests (SkillCompiler)
# ---------------------------------------------------------------------------


class TestSkillCompilerVerificationGate:
    def test_fewer_than_two_verified_runs_rejected(self) -> None:
        compiler = SkillCompiler(min_verified_runs=2)
        with pytest.raises(CompilationGateError, match="verified=0"):
            compiler.compile_workflow("deploy_service", [])
        with pytest.raises(CompilationGateError, match="verified=1"):
            compiler.compile_workflow("deploy_service", [_make_trajectory("only-1")])

    @pytest.mark.parametrize(
        "bad_receipt",
        [
            _make_verified_receipt(verified=False),
            _make_verified_receipt(verified=1),
            _make_verified_receipt(exit_code=1),
            _make_verified_receipt(exit_code=False),
            _make_verified_receipt(assertions_passed=2, assertions_total=3),
            _make_verified_receipt(assertions_passed=0, assertions_total=0),
            _make_verified_receipt(abstained=True),
        ],
    )
    def test_unverified_receipts_rejected_by_gate(self, bad_receipt: VerificationReceipt) -> None:
        good = _make_trajectory("good-1")
        bad = _make_trajectory("bad-1", verification=bad_receipt)
        with pytest.raises(CompilationGateError, match="verified=1, rejected=1"):
            SkillCompiler().compile_workflow("deploy_service", [good, bad])

    def test_divergent_step_sequences_rejected(self) -> None:
        compiler = SkillCompiler()
        base = _make_trajectory("s-base")

        # Step count mismatch
        diff_len = _make_trajectory("s-len", steps=[base.steps[0]])
        with pytest.raises(CompilationGateError, match="step count mismatch"):
            compiler.compile_workflow("deploy_service", [base, diff_len])

        # Modality mismatch
        diff_mod = _make_trajectory("s-mod")
        diff_mod.steps[0].modality = "browser_dom_uia"
        with pytest.raises(CompilationGateError, match="signature mismatch"):
            compiler.compile_workflow("deploy_service", [base, diff_mod])

        # Action mismatch
        diff_act = _make_trajectory("s-act")
        diff_act.steps[1].action = "delete_deployment"
        with pytest.raises(CompilationGateError, match="signature mismatch"):
            compiler.compile_workflow("deploy_service", [base, diff_act])

        # Expected exit code mismatch
        diff_rc = _make_trajectory("s-rc")
        diff_rc.steps[0].expected_exit_code = 2
        with pytest.raises(CompilationGateError, match="signature mismatch"):
            compiler.compile_workflow("deploy_service", [base, diff_rc])

        # Param key mismatch
        diff_keys = _make_trajectory("s-keys")
        diff_keys.steps[0].params = {"service": "auth", "region": "us-east"}
        with pytest.raises(CompilationGateError, match="params key mismatch"):
            compiler.compile_workflow("deploy_service", [base, diff_keys])


# ---------------------------------------------------------------------------
# 5. Automatic Receipt-Logged System-2 Fallback Tests (SkillExecutor)
# ---------------------------------------------------------------------------


class TestSkillExecutorFallbackAndReceipts:
    @staticmethod
    def _base_manifest(
        *,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        steps: list[TrajectoryStep] | None = None,
        input_schema: list[InputParamSpec] | None = None,
    ) -> CompiledSkillManifest:
        manifest = CompiledSkillManifest(
            skill_id="demo-v1-0-0",
            workflow_name="demo",
            version="1.0.0",
            input_schema=input_schema
            if input_schema is not None
            else [
                InputParamSpec(name="count", param_type="int", required=True),
                InputParamSpec(name="flag", param_type="bool", required=True),
                InputParamSpec(name="mode", param_type="str", required=False, default="fast", allowed_values=["fast", "safe"]),
            ],
            preconditions=preconditions or [],
            steps=steps
            if steps is not None
            else [
                TrajectoryStep(
                    0,
                    "cli_api",
                    "run",
                    params={"count": "{{count}}", "flag": "{{flag}}", "mode": "{{mode}}"},
                    expected_exit_code=0,
                )
            ],
            postconditions=postconditions or [],
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        return manifest

    def test_optional_default_applied_and_system1_hit(self, tmp_path: Path) -> None:
        captured: list[dict[str, Any]] = []
        log_path = tmp_path / "exec.jsonl"
        executor = SkillExecutor(
            step_runner=lambda _step, params: (captured.append(params), {"exit_code": 0, "ok": True})[1],
            receipt_log_path=log_path,
            clock=_FakeClock(),
        )
        receipt = executor.execute(self._base_manifest(), {"count": 3, "flag": True})

        assert captured == [{"count": 3, "flag": True, "mode": "fast"}]
        assert receipt.execution_mode == "system1_compiled"
        assert receipt.hit_or_miss == "hit"
        assert receipt.fallback_to_system2 is False
        assert receipt.fallback_reason is None
        assert receipt.error_details is None
        assert receipt.success is True
        assert receipt.outputs == {"exit_code": 0, "ok": True}
        logged = _read_jsonl(log_path)
        assert len(logged) == 1
        assert logged[0] == receipt.to_dict()

    @pytest.mark.parametrize(
        "bad_inputs",
        [
            "not-a-dict",
            {"flag": True},  # missing required count
            {"count": "3", "flag": True},  # wrong type
            {"count": True, "flag": True},  # bool passed for int
            {"count": 3, "flag": 1},  # int passed for bool
            {"count": 3, "flag": True, "mode": "turbo"},  # allowed_values violation
        ],
    )
    def test_schema_mismatch_triggers_logged_system2_fallback(self, tmp_path: Path, bad_inputs: Any) -> None:
        log_path = tmp_path / "schema_fb.jsonl"
        fb_calls: list[tuple[str, dict[str, Any]]] = []

        def fallback(_m: CompiledSkillManifest, _i: dict[str, Any], reason: str, details: dict[str, Any]) -> dict[str, Any]:
            fb_calls.append((reason, details))
            return {"recovered": True, "tokens_used": 100}

        executor = SkillExecutor(
            step_runner=lambda _s, _p: (_ for _ in ()).throw(AssertionError("step_runner must not run")),
            system2_fallback=fallback,
            receipt_log_path=log_path,
            clock=_FakeClock(),
        )
        receipt = executor.execute(self._base_manifest(), bad_inputs)

        assert receipt.execution_mode == "system2_fallback"
        assert receipt.hit_or_miss == "fallback_hit"
        assert receipt.fallback_to_system2 is True
        assert receipt.fallback_reason == "schema_mismatch"
        assert receipt.success is True
        assert receipt.tokens_used == 100
        assert receipt.error_details is not None and receipt.error_details["violations"]
        assert len(fb_calls) == 1
        assert _read_jsonl(log_path)[0]["fallback_reason"] == "schema_mismatch"

    @pytest.mark.parametrize(
        "condition,inputs,should_pass",
        [
            (SkillCondition("exists_ok", "inputs.count", "exists"), {"count": 1, "flag": True}, True),
            (SkillCondition("exists_bad", "inputs.missing", "exists"), {"count": 1, "flag": True}, False),
            (SkillCondition("non_empty_bad", "inputs.tag", "non_empty"), {"count": 1, "flag": True, "tag": ""}, False),
            (SkillCondition("eq_bool_int", "inputs.count", "equals", True), {"count": 1, "flag": True}, False),
            (SkillCondition("eq_ok", "inputs.count", "equals", 1), {"count": 1, "flag": True}, True),
            (SkillCondition("in_ok", "inputs.mode", "in", ["fast", "safe"]), {"count": 1, "flag": True, "mode": "safe"}, True),
            (SkillCondition("in_bad", "inputs.count", "in", [True, False]), {"count": 1, "flag": True}, False),
            (SkillCondition("gt_ok", "inputs.count", "gt", 2), {"count": 3, "flag": True}, True),
            (SkillCondition("gt_bool", "inputs.flag", "gt", 0), {"count": 3, "flag": True}, False),
            (SkillCondition("gte_ok", "inputs.count", "gte", 3), {"count": 3, "flag": True}, True),
            (SkillCondition("gte_bad", "inputs.count", "gte", 4), {"count": 3, "flag": True}, False),
            (SkillCondition("lt_ok", "inputs.count", "lt", 5), {"count": 3, "flag": True}, True),
            (SkillCondition("lt_bool", "inputs.flag", "lt", 2), {"count": 3, "flag": True}, False),
            (SkillCondition("lte_ok", "inputs.count", "lte", 3), {"count": 3, "flag": True}, True),
            (SkillCondition("lte_bad", "inputs.count", "lte", 2), {"count": 3, "flag": True}, False),
            (SkillCondition("type_is_int_ok", "inputs.count", "type_is", "int"), {"count": 3, "flag": True}, True),
            (SkillCondition("type_is_int_bool", "inputs.flag", "type_is", "int"), {"count": 3, "flag": True}, False),
        ],
    )
    def test_precondition_operators_and_strict_bool_rejection(
        self,
        condition: SkillCondition,
        inputs: dict[str, Any],
        should_pass: bool,
    ) -> None:
        executor = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d: {"fallback": True},
            clock=_FakeClock(),
        )
        receipt = executor.execute(self._base_manifest(preconditions=[condition]), inputs)
        if should_pass:
            assert receipt.execution_mode == "system1_compiled"
            assert receipt.hit_or_miss == "hit"
        else:
            assert receipt.execution_mode == "system2_fallback"
            assert receipt.fallback_reason == "precondition_failed"
            assert receipt.hit_or_miss == "fallback_hit"

    def test_runtime_step_failures_trigger_fallback(self, tmp_path: Path) -> None:
        log_path = tmp_path / "runtime.jsonl"
        fallback = lambda _m, _i, _r, _d: {"recovered": True}

        # 1. Missing template key
        m_missing = self._base_manifest(
            steps=[TrajectoryStep(0, "cli_api", "run", params={"bad": "{{no_such_key}}"})]
        )
        ex_missing = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=fallback,
            receipt_log_path=log_path,
            clock=_FakeClock(),
        )
        r1 = ex_missing.execute(m_missing, {"count": 1, "flag": True})
        assert r1.fallback_reason == "runtime_error"
        assert r1.error_details is not None and r1.error_details["stage"] == "template_render"

        # 2. step_runner raises
        ex_exc = SkillExecutor(
            step_runner=lambda _s, _p: (_ for _ in ()).throw(RuntimeError("boom")),
            system2_fallback=fallback,
            receipt_log_path=log_path,
            clock=_FakeClock(),
        )
        r2 = ex_exc.execute(self._base_manifest(), {"count": 1, "flag": True})
        assert r2.fallback_reason == "runtime_error"
        assert r2.error_details is not None and r2.error_details["stage"] == "step_runner"
        assert r2.error_details["error_type"] == "RuntimeError"

        # 3. step_runner returns non-dict
        ex_nondict = SkillExecutor(
            step_runner=lambda _s, _p: "not-a-dict",  # type: ignore[return-value]
            system2_fallback=fallback,
            receipt_log_path=log_path,
            clock=_FakeClock(),
        )
        r3 = ex_nondict.execute(self._base_manifest(), {"count": 1, "flag": True})
        assert r3.fallback_reason == "runtime_error"
        assert r3.error_details is not None and r3.error_details["stage"] == "step_result"

        # 4. non-zero and bool exit_code
        for bad_rc in (1, False):
            ex_rc = SkillExecutor(
                step_runner=lambda _s, _p, rc=bad_rc: {"exit_code": rc},
                system2_fallback=fallback,
                receipt_log_path=log_path,
                clock=_FakeClock(),
            )
            r_rc = ex_rc.execute(self._base_manifest(), {"count": 1, "flag": True})
            assert r_rc.fallback_reason == "runtime_error"
            assert r_rc.error_details is not None and r_rc.error_details["stage"] == "exit_code"

        assert len(_read_jsonl(log_path)) == 5

    def test_postcondition_failure_nested_dot_paths(self, tmp_path: Path) -> None:
        log_path = tmp_path / "post.jsonl"
        manifest = self._base_manifest(
            postconditions=[
                SkillCondition("nested_status", "outputs.result.items.0.state", "equals", "ready")
            ]
        )
        executor = SkillExecutor(
            step_runner=lambda _s, _p: {
                "exit_code": 0,
                "result": {"items": [{"state": "degraded"}]},
            },
            system2_fallback=lambda _m, _i, _r, _d: {"recovered": True},
            receipt_log_path=log_path,
            clock=_FakeClock(),
        )
        receipt = executor.execute(manifest, {"count": 2, "flag": False})
        assert receipt.execution_mode == "system2_fallback"
        assert receipt.fallback_reason == "postcondition_failed"
        assert receipt.hit_or_miss == "fallback_hit"
        assert receipt.error_details is not None
        assert receipt.error_details["violations"][0]["field_path"] == "outputs.result.items.0.state"
        assert len(_read_jsonl(log_path)) == 1

    def test_rollback_disable_enabled_false_and_reenable(self) -> None:
        manifest = self._base_manifest()
        executor = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d: {"fb": True},
            clock=_FakeClock(),
        )

        manifest.disable(reason="bad deploy")
        r_rb = executor.execute(manifest, {"count": 1, "flag": True})
        assert r_rb.fallback_reason == "rollback_disabled"
        assert r_rb.error_details is not None and r_rb.error_details["reason"] == "bad deploy"

        manifest.enable()
        manifest.enabled = False
        r_dis = executor.execute(manifest, {"count": 1, "flag": True})
        assert r_dis.fallback_reason == "skill_disabled"

        manifest.enable()
        r_ok = executor.execute(manifest, {"count": 1, "flag": True})
        assert r_ok.execution_mode == "system1_compiled"
        assert r_ok.hit_or_miss == "hit"

    def test_fallback_absent_exception_and_malformed_return(self, tmp_path: Path) -> None:
        log_path = tmp_path / "fb_errors.jsonl"
        manifest = self._base_manifest()
        manifest.disable(reason="forced")

        # Fallback absent
        r_none = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=None,
            receipt_log_path=log_path,
            clock=_FakeClock(),
        ).execute(manifest, {"count": 1, "flag": True})
        assert r_none.success is False
        assert r_none.hit_or_miss == "miss"
        assert r_none.outputs is None
        assert r_none.fallback_reason == "rollback_disabled"
        assert r_none.error_details is not None and "fallback_error" not in r_none.error_details

        # Fallback raises
        r_exc = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d: (_ for _ in ()).throw(ValueError("s2 down")),
            receipt_log_path=log_path,
            clock=_FakeClock(),
        ).execute(manifest, {"count": 1, "flag": True})
        assert r_exc.success is False
        assert r_exc.hit_or_miss == "miss"
        assert r_exc.outputs is None
        assert r_exc.error_details is not None
        assert r_exc.error_details["fallback_error"] == {
            "error_type": "ValueError",
            "error_message": "s2 down",
        }

        # Fallback malformed
        r_mal = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d: ["not", "dict"],  # type: ignore[return-value]
            receipt_log_path=log_path,
            clock=_FakeClock(),
        ).execute(manifest, {"count": 1, "flag": True})
        assert r_mal.success is False
        assert r_mal.hit_or_miss == "miss"
        assert r_mal.outputs is None
        assert r_mal.error_details is not None
        assert r_mal.error_details["fallback_error"]["error_type"] == "TypeError"

        assert len(_read_jsonl(log_path)) == 3


# ---------------------------------------------------------------------------
# 6. Paired Replay Benchmark (HONEST Deterministic Unit Replay Benchmark)
# ---------------------------------------------------------------------------


class TestPairedReplayBenchmark:
    def test_deterministic_unit_paired_replay_benchmark(self, tmp_path: Path) -> None:
        """HONEST deterministic unit paired replay benchmark (NO live LLM calls).

        Compares recorded System-2 WAL trajectory token counts and latencies
        against compiled System-1 ``SkillExecutor`` replay using a deterministic
        injected clock over N=20 paired tasks.
        """
        s2_step_latencies = [400.0, 650.0, 350.0]
        s2_step_tokens = [300, 500, 200]
        s2_total_latency = sum(s2_step_latencies)  # 1400.0 ms / task
        s2_total_tokens = sum(s2_step_tokens)  # 1000 tokens / task

        def _s2_traj(idx: int, service: str, replicas: int) -> WorkflowTrajectory:
            return WorkflowTrajectory(
                trajectory_id=f"wal-s2-{idx}",
                workflow_name="rollout_service",
                inputs={"service": service, "replicas": replicas},
                steps=[
                    TrajectoryStep(
                        0,
                        "cli_api",
                        "check_health",
                        params={"service": service},
                        latency_ms=s2_step_latencies[0],
                        tokens_used=s2_step_tokens[0],
                    ),
                    TrajectoryStep(
                        1,
                        "cli_api",
                        "scale",
                        params={"service": service, "replicas": replicas},
                        latency_ms=s2_step_latencies[1],
                        tokens_used=s2_step_tokens[1],
                    ),
                    TrajectoryStep(
                        2,
                        "cli_api",
                        "verify_ready",
                        params={"service": service, "replicas": replicas},
                        latency_ms=s2_step_latencies[2],
                        tokens_used=s2_step_tokens[2],
                    ),
                ],
                outputs={"exit_code": 0, "service": service, "replicas": replicas, "ready": True},
                verification=_make_verified_receipt(assertions_passed=3, assertions_total=3),
                source_tier="system2_llm",
                total_latency_ms=s2_total_latency,
                total_tokens=s2_total_tokens,
            )

        wal_path = _write_wal_jsonl(
            tmp_path / "system2_wal.jsonl",
            [
                _s2_traj(0, "auth", 2),
                _s2_traj(1, "billing", 3),
                _s2_traj(2, "search", 4),
            ],
        )
        compiler = SkillCompiler(min_verified_runs=2)
        manifests = compiler.compile_from_wal(wal_path, version="1.0.0")
        assert len(manifests) == 1
        manifest = manifests[0]
        manifest.postconditions = [SkillCondition("ready_true", "outputs.ready", "equals", True)]
        manifest.manifest_sha256 = manifest.compute_sha256()

        clock = _FakeClock()

        def step_runner(step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
            clock.advance(0.0005)  # 0.5 ms deterministic step latency
            if step.action == "verify_ready":
                return {
                    "exit_code": 0,
                    "service": params["service"],
                    "replicas": params["replicas"],
                    "ready": True,
                }
            return {"exit_code": 0, "service": params["service"]}

        receipt_log = tmp_path / "replay_receipts.jsonl"
        executor = SkillExecutor(
            step_runner=step_runner,
            receipt_log_path=receipt_log,
            clock=clock,
        )

        n_tasks = 20
        s1_hits = 0
        s1_total_latency_ms = 0.0
        s1_total_tokens = 0
        baseline_total_latency_ms = 0.0
        baseline_total_tokens = 0

        for idx in range(n_tasks):
            svc = f"svc-{idx:02d}"
            reps = (idx % 5) + 1
            expected = {"exit_code": 0, "service": svc, "replicas": reps, "ready": True}
            receipt = executor.execute(manifest, {"service": svc, "replicas": reps})

            assert receipt.success is True
            assert receipt.execution_mode == "system1_compiled"
            assert receipt.hit_or_miss == "hit"
            assert receipt.fallback_to_system2 is False
            assert receipt.outputs == expected
            assert receipt.tokens_used == 0

            s1_hits += 1
            s1_total_latency_ms += receipt.latency_ms
            s1_total_tokens += receipt.tokens_used
            baseline_total_latency_ms += s2_total_latency
            baseline_total_tokens += s2_total_tokens

        assert s1_hits == n_tasks
        assert s1_total_tokens == 0
        assert baseline_total_tokens > 0
        assert s1_total_latency_ms < baseline_total_latency_ms
        assert len(_read_jsonl(receipt_log)) == n_tasks

        summary = {
            "benchmark_type": "deterministic_unit_paired_replay",
            "live_llm_calls": False,
            "n_tasks": n_tasks,
            "s1_hit_rate": s1_hits / n_tasks,
            "baseline_s2_total_tokens": baseline_total_tokens,
            "compiled_s1_total_tokens": s1_total_tokens,
            "baseline_s2_total_latency_ms": round(baseline_total_latency_ms, 3),
            "compiled_s1_total_latency_ms": round(s1_total_latency_ms, 3),
            "latency_speedup_x": round(baseline_total_latency_ms / s1_total_latency_ms, 2),
        }
        print(f"BENCHMARK_JSON: {json.dumps(summary, sort_keys=True)}")


# ---------------------------------------------------------------------------
# 7. Pass-1 Astra Sniper Regression Tests (All 12 P1/P2 Items)
# ---------------------------------------------------------------------------


class TestAstraPass1Regressions:
    def test_p1_01_malformed_paid_result_consumes_cumulative_cost(self) -> None:
        invoked: list[ModalityTier] = []

        def malformed_paid(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            invoked.append(ModalityTier.CLI_API)
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS,
                payload=["not", "a", "dict"],  # type: ignore[arg-type]
                cost_units=1.0,
            )

        def next_tier(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            invoked.append(ModalityTier.BROWSER_DOM_UIA)
            return ModalityAttemptResult(
                tier=ModalityTier.BROWSER_DOM_UIA,
                outcome=ModalityOutcome.SUCCESS,
                payload={"ok": True},
                cost_units=0.5,
            )

        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: malformed_paid,
                ModalityTier.BROWSER_DOM_UIA: next_tier,
            },
            clock=_FakeClock(),
        )
        receipt = router.route(
            ModalityRouteRequest(task_id="p1-01", action="run", max_total_cost_units=1.0)
        )
        assert invoked == [ModalityTier.CLI_API]
        assert receipt.success is False
        assert receipt.cost_units == pytest.approx(1.0)
        assert receipt.escalation_chain[0]["outcome"] == "error"
        assert receipt.escalation_chain[0]["cost_units"] == pytest.approx(1.0)
        assert receipt.escalation_chain[1]["outcome"] == "budget_exceeded"

    def test_p1_02_allow_system2_fallback_validated_and_snapshotted(self) -> None:
        router = ModalityRouter(clock=_FakeClock())
        with pytest.raises(ValueError):
            router.route(
                ModalityRouteRequest(
                    task_id="p1-02-bad",
                    action="run",
                    allow_system2_fallback="false",  # type: ignore[arg-type]
                )
            )

        s2_called = False

        def mutating_cli(req: ModalityRouteRequest) -> ModalityAttemptResult:
            req.allow_system2_fallback = True
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.DECLINED,
                reason="mutated flag mid-route",
            )

        def s2(_req: ModalityRouteRequest) -> ModalityAttemptResult:
            nonlocal s2_called
            s2_called = True
            return ModalityAttemptResult(
                tier=ModalityTier.SYSTEM2_LLM,
                outcome=ModalityOutcome.SUCCESS,
                payload={"should": "not run"},
            )

        router2 = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: mutating_cli,
                ModalityTier.SYSTEM2_LLM: s2,
            },
            clock=_FakeClock(),
        )
        receipt = router2.route(
            ModalityRouteRequest(task_id="p1-02-snap", action="run", allow_system2_fallback=False)
        )
        assert s2_called is False
        assert receipt.success is False
        assert receipt.fallback_to_system2 is False
        assert receipt.escalation_chain[-1]["reason"] == "system2_fallback_disallowed_by_request"

    def test_p2_10_raw_string_tier_rejected_as_tier_mismatch(self) -> None:
        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: lambda _req: ModalityAttemptResult(
                    tier="cli_api",  # type: ignore[arg-type]
                    outcome=ModalityOutcome.SUCCESS,
                    payload={"ok": True},
                )
            },
            clock=_FakeClock(),
        )
        receipt = router.route(ModalityRouteRequest(task_id="p2-10", action="run"))
        assert receipt.success is False
        assert receipt.escalation_chain[0]["outcome"] == "error"
        assert receipt.escalation_chain[0]["error_type"] == "TierMismatchError"

    def test_p2_11_huge_int_cost_units_overflow_caught_as_malformed(self) -> None:
        router = ModalityRouter(
            adapters={
                ModalityTier.CLI_API: lambda _req: ModalityAttemptResult(
                    tier=ModalityTier.CLI_API,
                    outcome=ModalityOutcome.SUCCESS,
                    payload={"ok": True},
                    cost_units=10**400,  # type: ignore[arg-type]
                )
            },
            clock=_FakeClock(),
        )
        receipt = router.route(ModalityRouteRequest(task_id="p2-11", action="run"))
        assert receipt.success is False
        assert receipt.escalation_chain[0]["outcome"] == "error"
        assert receipt.escalation_chain[0]["error_type"] == "MalformedAdapterResult"

    def test_p1_03_duplicate_trajectory_ids_and_empty_steps_rejected(self) -> None:
        compiler = SkillCompiler(min_verified_runs=2)
        t1 = _make_trajectory("dup-id")
        t2 = _make_trajectory("dup-id")
        with pytest.raises(CompilationGateError, match="[Dd]uplicate"):
            compiler.compile_workflow("deploy_service", [t1, t2])

        e1 = _make_trajectory("empty-1", steps=[])
        e2 = _make_trajectory("empty-2", steps=[])
        with pytest.raises(CompilationGateError, match="step"):
            compiler.compile_workflow("deploy_service", [e1, e2])

    def test_p1_04_tampered_or_missing_manifest_sha256_fails_closed(self) -> None:
        step_called = False

        def runner(_s: TrajectoryStep, _p: dict[str, Any]) -> dict[str, Any]:
            nonlocal step_called
            step_called = True
            return {"exit_code": 0}

        executor = SkillExecutor(
            step_runner=runner,
            system2_fallback=lambda _m, _i, _r, _d: {"recovered": True},
            clock=_FakeClock(),
        )

        # Missing sha256
        m_missing = CompiledSkillManifest(
            skill_id="s-1",
            workflow_name="wf",
            version="1.0.0",
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        r_missing = executor.execute(m_missing, {})
        assert step_called is False
        assert r_missing.execution_mode == "system2_fallback"
        assert r_missing.fallback_reason == "runtime_error"
        assert r_missing.error_details is not None
        assert r_missing.error_details["stage"] == "manifest_integrity"

        # Tampered sha256
        m_tampered = CompiledSkillManifest(
            skill_id="s-2",
            workflow_name="wf",
            version="1.0.0",
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        m_tampered.manifest_sha256 = m_tampered.compute_sha256()
        m_tampered.steps[0].action = "evil_action"
        r_tampered = executor.execute(m_tampered, {})
        assert step_called is False
        assert r_tampered.fallback_reason == "runtime_error"
        assert r_tampered.error_details is not None
        assert r_tampered.error_details["stage"] == "manifest_integrity"

        # disable() / enable() still work cleanly on a valid manifest
        m_valid = CompiledSkillManifest(
            skill_id="s-3",
            workflow_name="wf",
            version="1.0.0",
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        m_valid.manifest_sha256 = m_valid.compute_sha256()
        m_valid.disable(reason="pause")
        r_dis = executor.execute(m_valid, {})
        assert r_dis.fallback_reason == "rollback_disabled"
        m_valid.enable()
        r_ok = executor.execute(m_valid, {})
        assert r_ok.execution_mode == "system1_compiled"
        assert step_called is True

    def test_p1_05_unmatched_varying_param_and_numeric_string_roundtrip_rejected(self) -> None:
        compiler = SkillCompiler()

        # Unmatched varying param must NOT silently fall back to run 0 literal
        t1 = _make_trajectory("uv-1", inputs={"svc": "a"}, steps=[TrajectoryStep(0, "cli_api", "run", {"x": "foo"})])
        t2 = _make_trajectory("uv-2", inputs={"svc": "b"}, steps=[TrajectoryStep(0, "cli_api", "run", {"x": "bar"})])
        with pytest.raises(CompilationGateError):
            compiler.compile_workflow("deploy_service", [t1, t2])

        # Numeric-string "2" vs int 2 round-trip must NOT silently coerce
        n1 = _make_trajectory("ns-1", inputs={"n": 2}, steps=[TrajectoryStep(0, "cli_api", "run", {"val": "2"})])
        n2 = _make_trajectory("ns-2", inputs={"n": 5}, steps=[TrajectoryStep(0, "cli_api", "run", {"val": "5"})])
        with pytest.raises(CompilationGateError):
            compiler.compile_workflow("deploy_service", [n1, n2])

    def test_p1_06_optional_param_invalid_default_triggers_schema_mismatch(self) -> None:
        executor = SkillExecutor(
            step_runner=lambda _s, _p: (_ for _ in ()).throw(AssertionError("should not run")),
            system2_fallback=lambda _m, _i, _r, _d: {"recovered": True},
            clock=_FakeClock(),
        )

        # Wrong type default (bool for int)
        m_bad_type = CompiledSkillManifest(
            skill_id="d-1",
            workflow_name="wf",
            version="1.0.0",
            input_schema=[InputParamSpec(name="n", param_type="int", required=False, default=True)],
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        m_bad_type.manifest_sha256 = m_bad_type.compute_sha256()
        r1 = executor.execute(m_bad_type, {})
        assert r1.fallback_reason == "schema_mismatch"

        # Valid type default not in allowed_values
        m_bad_allowed = CompiledSkillManifest(
            skill_id="d-2",
            workflow_name="wf",
            version="1.0.0",
            input_schema=[
                InputParamSpec(name="mode", param_type="str", required=False, default="gamma", allowed_values=["alpha", "beta"])
            ],
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        m_bad_allowed.manifest_sha256 = m_bad_allowed.compute_sha256()
        r2 = executor.execute(m_bad_allowed, {})
        assert r2.fallback_reason == "schema_mismatch"

    def test_p1_07_bool_expected_exit_code_rejected_everywhere(self) -> None:
        with pytest.raises(ValueError):
            TrajectoryStep.from_dict(
                {"step_index": 0, "modality": "cli_api", "action": "run", "expected_exit_code": True}
            )

        t1 = _make_trajectory("ec-1", steps=[TrajectoryStep(0, "cli_api", "run", expected_exit_code=True)])  # type: ignore[arg-type]
        t2 = _make_trajectory("ec-2", steps=[TrajectoryStep(0, "cli_api", "run", expected_exit_code=True)])  # type: ignore[arg-type]
        with pytest.raises(CompilationGateError):
            SkillCompiler().compile_workflow("deploy_service", [t1, t2])

        manifest = CompiledSkillManifest(
            skill_id="ec-m",
            workflow_name="wf",
            version="1.0.0",
            steps=[TrajectoryStep(0, "cli_api", "run", expected_exit_code=True)],  # type: ignore[arg-type]
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        receipt = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d: {"recovered": True},
            clock=_FakeClock(),
        ).execute(manifest, {})
        assert receipt.fallback_reason == "runtime_error"
        assert receipt.error_details is not None
        assert receipt.error_details["stage"] == "expected_exit_code"

    def test_p1_08_in_operator_dict_strict_bool_and_unhashable(self) -> None:
        executor = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d: {"recovered": True},
            clock=_FakeClock(),
        )

        # bool True must NOT match int key 1
        m_bool = CompiledSkillManifest(
            skill_id="in-1",
            workflow_name="wf",
            version="1.0.0",
            input_schema=[InputParamSpec(name="flag", param_type="bool", required=True)],
            preconditions=[SkillCondition("in_dict", "inputs.flag", "in", {1: "one"})],
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        m_bool.manifest_sha256 = m_bool.compute_sha256()
        r_bool = executor.execute(m_bool, {"flag": True})
        assert r_bool.fallback_reason == "precondition_failed"

        # unhashable list operand must NOT raise TypeError
        m_list = CompiledSkillManifest(
            skill_id="in-2",
            workflow_name="wf",
            version="1.0.0",
            input_schema=[InputParamSpec(name="items", param_type="list", required=True)],
            preconditions=[SkillCondition("in_dict_list", "inputs.items", "in", {"a": 1})],
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        m_list.manifest_sha256 = m_list.compute_sha256()
        r_list = executor.execute(m_list, {"items": ["a"]})
        assert r_list.fallback_reason == "precondition_failed"

    def test_p2_09_failed_step_preserves_tokens_used_plus_fallback_tokens(self) -> None:
        manifest = CompiledSkillManifest(
            skill_id="tok-1",
            workflow_name="wf",
            version="1.0.0",
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        receipt = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 1, "tokens_used": 42},
            system2_fallback=lambda _m, _i, _r, _d: {"recovered": True, "tokens_used": 10},
            clock=_FakeClock(),
        ).execute(manifest, {})
        assert receipt.fallback_reason == "runtime_error"
        assert receipt.tokens_used == 52

    @pytest.mark.parametrize("bad_fb_rc", [1, False])
    def test_p2_12_fallback_nonzero_or_bool_exit_code_marks_miss_and_preserves_tokens(
        self, bad_fb_rc: Any
    ) -> None:
        manifest = CompiledSkillManifest(
            skill_id="fb-rc",
            workflow_name="wf",
            version="1.0.0",
            steps=[TrajectoryStep(0, "cli_api", "run")],
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        manifest.disable(reason="forced")
        receipt = SkillExecutor(
            step_runner=lambda _s, _p: {"exit_code": 0},
            system2_fallback=lambda _m, _i, _r, _d, rc=bad_fb_rc: {"exit_code": rc, "tokens_used": 99},
            clock=_FakeClock(),
        ).execute(manifest, {})
        assert receipt.success is False
        assert receipt.hit_or_miss == "miss"
        assert receipt.outputs is None
        assert receipt.tokens_used == 99
        assert receipt.error_details is not None
        assert receipt.error_details["fallback_error"]["error_type"] == "FallbackExitCodeError"
