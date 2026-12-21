"""Tests and seeded Pareto simulation benchmark for Wave 24-B Routing Economy."""

from __future__ import annotations

import math
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.causal_replay import LoggedTrace, evaluate_routing_policy_dr_ope
from fractalpus.jev_features import ROUTING_CONTEXT_DIM, extract_routing_context_vector
from fractalpus.modality_router import ModalityRouteRequest, ModalityRouter
from fractalpus.routing_economy import (
    DEFAULT_ARMS,
    ArmSpec,
    DiscountedLinUCB,
    HarnessKind,
    LagrangianBudgetDual,
    PromotionGate,
    RoutingEconomy,
    filter_allowed_arms,
)
from fractalpus.topology_router import route_topology


# ---------------------------------------------------------------------------
# 1. Context vector extraction (<1ms latency, 7-dim [0.0, 1.0] + 1.0 bias)
# ---------------------------------------------------------------------------


def test_extract_routing_context_vector_shape_bounds_and_latency() -> None:
    assert ROUTING_CONTEXT_DIM == 7

    tasks = [
        {},
        {
            "risk": 0.9,
            "file_count": 12,
            "diff_entropy": 0.85,
            "failure_streak": 3,
            "tier": "L2",
            "domain": "security",
        },
        {
            "risk": -5.0,
            "file_count": 10000,
            "diff_entropy": 99.0,
            "failure_streak": -1,
            "tier": 99,
            "domain": "core",
        },
    ]

    for task in tasks:
        vec = extract_routing_context_vector(task)
        assert isinstance(vec, list)
        assert len(vec) == 7
        for val in vec[:6]:
            assert 0.0 <= val <= 1.0
        assert vec[6] == 1.0

    # Latency check: average over 200 calls must be well under 1ms
    sample = tasks[1]
    t0 = time.perf_counter()
    for _ in range(200):
        extract_routing_context_vector(sample)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0 / 200.0
    assert elapsed_ms < 1.0, f"Expected <1ms per call, got {elapsed_ms:.4f}ms"


# ---------------------------------------------------------------------------
# 2. DiscountedLinUCB convergence + JSON & SQLite-WAL persistence
# ---------------------------------------------------------------------------


def test_discounted_linucb_convergence_and_persistence(tmp_path: Path) -> None:
    arms = [
        ArmSpec(
            arm_id="cheap_arm",
            harness=HarnessKind.LOCAL_JEV,
            model_or_tool="local_jev_rule",
            cost_units=0.0,
            base_quality=0.6,
            min_risk_floor=0.0,
            max_risk_ceiling=0.5,
        ),
        ArmSpec(
            arm_id="strong_arm",
            harness=HarnessKind.GEMINI,
            model_or_tool="gemini_hydrogen_medium",
            cost_units=2.0,
            base_quality=0.95,
            min_risk_floor=0.0,
            max_risk_ceiling=1.0,
        ),
    ]
    bandit = DiscountedLinUCB(dim=7, alpha=0.5, l2_reg=1.0, gamma=0.98, arms=arms)

    rng = random.Random(42)
    easy_ctx = [0.1, 0.1, 0.1, 0.0, 0.2, 0.3, 1.0]
    hard_ctx = [0.9, 0.8, 0.9, 0.5, 0.8, 0.7, 1.0]

    # Train on heterogeneous synthetic tasks:
    # easy_ctx -> cheap_arm has higher reward (0.9 vs 0.4)
    # hard_ctx -> strong_arm has higher reward (0.95 vs 0.2)
    for _ in range(40):
        bandit.update("cheap_arm", easy_ctx, 0.9 + rng.uniform(-0.02, 0.02))
        bandit.update("strong_arm", easy_ctx, 0.4 + rng.uniform(-0.02, 0.02))
        bandit.update("cheap_arm", hard_ctx, 0.2 + rng.uniform(-0.02, 0.02))
        bandit.update("strong_arm", hard_ctx, 0.95 + rng.uniform(-0.02, 0.02))

    easy_scores = bandit.score(easy_ctx)
    hard_scores = bandit.score(hard_ctx)
    assert easy_scores["cheap_arm"] > easy_scores["strong_arm"]
    assert hard_scores["strong_arm"] > hard_scores["cheap_arm"]

    # JSON persistence round-trip
    json_path = tmp_path / "bandit_state.json"
    bandit.save(json_path)
    assert json_path.exists()
    loaded_json = DiscountedLinUCB.from_dict(bandit.to_dict())
    assert loaded_json.score(easy_ctx) == pytest.approx(easy_scores)
    assert loaded_json.score(hard_ctx) == pytest.approx(hard_scores)

    # SQLite-WAL persistence round-trip via RoutingEconomy
    db_path = tmp_path / "economy_state.sqlite"
    econ = RoutingEconomy(arms=arms, total_budget=50.0, mode="active")
    econ.record_outcome({"risk": 0.9, "file_count": 10}, "strong_arm", quality=0.95, cost_units=2.0)
    econ.save(db_path)
    assert db_path.exists()

    econ_reloaded = RoutingEconomy(arms=arms, total_budget=50.0, mode="active")
    econ_reloaded.load(db_path)
    decision = econ_reloaded.select_arm({"risk": 0.9, "file_count": 10})
    assert decision.arm_id in {"cheap_arm", "strong_arm"}


# ---------------------------------------------------------------------------
# 3. LagrangianBudgetDual: budget respect & P0 risk-floor non-starvation
# ---------------------------------------------------------------------------


def test_lagrangian_budget_dual_respect_and_p0_non_starvation() -> None:
    dual = LagrangianBudgetDual(
        total_budget=10.0,
        remaining_budget=10.0,
        lambda_init=0.0,
        lr=0.5,
        max_lambda=10.0,
        p0_risk_threshold=0.75,
    )

    # Spending budget increases effective lambda
    lam0 = dual.effective_lambda()
    dual.record_spend(6.0)
    dual.update_dual(6.0)
    lam1 = dual.effective_lambda()
    assert lam1 > lam0
    assert dual.remaining_budget == pytest.approx(4.0)

    # Budget exhaustion: RoutingEconomy must not overrun remaining_budget
    econ = RoutingEconomy(total_budget=1.0, mode="active")
    # Spend the entire 1.0 budget
    econ.record_outcome({"risk": 0.2}, "gemini_hydrogen_low", quality=0.8, cost_units=1.0)
    # Next low-risk task must fall back to $0 local_jev_rule (zero overrun)
    low_risk_dec = econ.select_arm({"risk": 0.1, "file_count": 1})
    assert low_risk_dec.expected_cost == 0.0
    assert low_risk_dec.arm_id == "local_jev_rule"

    # P0 risk-floor non-starvation: even under high lambda, P0 task (risk >= 0.75)
    # must not be starved onto a weak arm if a stronger allowed arm is available.
    econ_p0 = RoutingEconomy(total_budget=100.0, mode="active")
    p0_dec = econ_p0.select_arm({"risk": 0.95, "file_count": 15, "diff_entropy": 0.9})
    assert p0_dec.arm_id != "local_jev_rule"


# ---------------------------------------------------------------------------
# 4. filter_allowed_arms: banned_models & Astra 1-pass PR cap
# ---------------------------------------------------------------------------


def test_filter_allowed_arms_banned_and_astra_cap() -> None:
    # Default banned list must exclude neon_high / neon_xhigh / claude / opus etc.
    allowed = filter_allowed_arms(
        DEFAULT_ARMS,
        banned_substrings=("neon-high", "neon_high", "neon-xhigh", "neon_xhigh", "claude", "opus"),
        is_child=True,
        max_astra_audits_per_pr=1,
        astra_passes_used=0,
    )
    allowed_ids = {a.arm_id for a in allowed}
    assert "gemini_neon_high" not in allowed_ids
    assert "gemini_neon_xhigh" not in allowed_ids
    assert "local_jev_rule" in allowed_ids
    assert any(a.harness == HarnessKind.ASTRA for a in allowed)

    # Astra 1-pass PR cap: when astra_passes_used >= 1, all Astra arms are filtered out
    allowed_after_astra = filter_allowed_arms(
        DEFAULT_ARMS,
        banned_substrings=("neon-high", "neon_high", "neon-xhigh", "neon_xhigh"),
        is_child=True,
        max_astra_audits_per_pr=1,
        astra_passes_used=1,
    )
    assert all(a.harness != HarnessKind.ASTRA for a in allowed_after_astra)


# ---------------------------------------------------------------------------
# 5. evaluate_routing_policy_dr_ope & PromotionGate
# ---------------------------------------------------------------------------


def test_dr_ope_and_promotion_gate_confirm_and_reject() -> None:
    # Construct 30 logged traces where target policy ("strong_arm") clearly beats baseline (0.4)
    traces_good = [
        LoggedTrace(
            trace_id=f"good-{i}",
            context={"risk": 0.5, "idx": i},
            action="strong_arm",
            reward=0.9,
            propensity=0.5,
            outcome_pred=0.85,
        )
        for i in range(30)
    ]
    ope_good = evaluate_routing_policy_dr_ope(
        traces_good,
        target_policy=lambda _ctx: "strong_arm",
        baseline_value=0.4,
        min_ess=20.0,
    )
    assert ope_good.verdict == "CONFIRMED"
    assert ope_good.ci_low > 0.4
    assert ope_good.ess >= 20.0

    gate = PromotionGate()
    promo_ok = gate.evaluate_candidate(
        traces_good,
        candidate_policy=lambda _ctx: "strong_arm",
        baseline_value=0.4,
        min_ess=20.0,
    )
    assert promo_ok.promoted is True

    # Fail-closed rejection on low ESS (too few samples)
    promo_low_ess = gate.evaluate_candidate(
        traces_good[:5],
        candidate_policy=lambda _ctx: "strong_arm",
        baseline_value=0.4,
        min_ess=20.0,
    )
    assert promo_low_ess.promoted is False

    # Fail-closed rejection on negative LCB (reward below baseline)
    traces_bad = [
        LoggedTrace(
            trace_id=f"bad-{i}",
            context={"risk": 0.5, "idx": i},
            action="weak_arm",
            reward=0.2,
            propensity=0.5,
            outcome_pred=0.25,
        )
        for i in range(30)
    ]
    promo_bad = gate.evaluate_candidate(
        traces_bad,
        candidate_policy=lambda _ctx: "weak_arm",
        baseline_value=0.5,
        min_ess=20.0,
    )
    assert promo_bad.promoted is False


# ---------------------------------------------------------------------------
# 6. TopologyRouter & ModalityRouter integration
# ---------------------------------------------------------------------------


def test_topology_router_and_modality_router_economy_integration() -> None:
    econ = RoutingEconomy(total_budget=50.0, mode="active")
    topo_dec = route_topology(
        {"risk": 0.3, "file_count": 2, "diff_entropy": 0.2},
        use_economy=True,
        economy=econ,
    )
    assert topo_dec.economy_decision is not None
    assert "arm_id" in topo_dec.economy_decision
    assert "shadow_mode" in topo_dec.economy_decision

    # ModalityRouter telemetry export
    mrouter = ModalityRouter(economy=econ)
    receipt = mrouter.route(ModalityRouteRequest(task_id="lint-1", action="run deterministic lint check"))
    telemetry = mrouter.export_economy_telemetry(receipt)
    assert isinstance(telemetry, dict)
    assert "cost_units" in telemetry
    assert "arm_id" in telemetry

    # CLI --economy flag smoke test
    repo_root = str(Path(__file__).resolve().parents[1])
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.topology_router",
            "--economy",
            "--budget",
            "25.0",
            "--task-json",
            '{"risk": 0.2}',
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 7. Reproducible seeded Pareto simulation benchmark
# ---------------------------------------------------------------------------


def test_seeded_pareto_simulation_benchmark() -> None:
    """Compare (i) always-strong, (ii) static rule, and (iii) RoutingEconomy."""
    rng = random.Random(20261220)
    n_tasks = 120

    # Synthetic workload: 70% easy/medium tasks, 30% hard/P0 tasks
    workload: list[dict[str, Any]] = []
    for i in range(n_tasks):
        is_hard = rng.random() < 0.30
        risk = rng.uniform(0.76, 0.98) if is_hard else rng.uniform(0.05, 0.45)
        workload.append(
            {
                "task_id": f"t_{i}",
                "risk": risk,
                "file_count": rng.randint(8, 25) if is_hard else rng.randint(1, 3),
                "diff_entropy": rng.uniform(0.7, 0.95) if is_hard else rng.uniform(0.05, 0.35),
                "failure_streak": rng.randint(1, 3) if is_hard else 0,
                "is_hard": is_hard,
            }
        )

    def oracle_outcome(task: dict[str, Any], arm_id: str) -> tuple[float, float]:
        is_hard = task["is_hard"]
        if arm_id == "local_jev_rule":
            return (0.35 if is_hard else 0.92), 0.0
        if arm_id == "gemini_hydrogen_low":
            return (0.65 if is_hard else 0.94), 0.5
        if arm_id == "gemini_hydrogen_medium":
            return (0.95 if is_hard else 0.96), 2.0
        return 0.90, 1.5

    # (i) Always-strong baseline
    strong_cost = 0.0
    strong_qual = 0.0
    for t in workload:
        q, c = oracle_outcome(t, "gemini_hydrogen_medium")
        strong_qual += q
        strong_cost += c

    # (ii) Static rule baseline (threshold on risk >= 0.5)
    static_cost = 0.0
    static_qual = 0.0
    for t in workload:
        arm = "gemini_hydrogen_medium" if t["risk"] >= 0.5 else "local_jev_rule"
        q, c = oracle_outcome(t, arm)
        static_qual += q
        static_cost += c

    # (iii) RoutingEconomy (LinUCB + Lagrangian)
    econ_arms = [
        a
        for a in DEFAULT_ARMS
        if a.arm_id in {"local_jev_rule", "gemini_hydrogen_low", "gemini_hydrogen_medium"}
    ]
    econ = RoutingEconomy(arms=econ_arms, total_budget=120.0, mode="active")
    econ_cost = 0.0
    econ_qual = 0.0
    for t in workload:
        dec = econ.select_arm(t)
        q, c = oracle_outcome(t, dec.arm_id)
        econ.record_outcome(t, dec.arm_id, quality=q, cost_units=c)
        econ_qual += q
        econ_cost += c

    avg_strong_qual = strong_qual / n_tasks
    avg_econ_qual = econ_qual / n_tasks

    # RoutingEconomy must slash cost vs always-strong while preserving >=90% quality
    assert econ_cost < strong_cost * 0.75
    assert avg_econ_qual >= avg_strong_qual * 0.90
    assert not math.isnan(econ_cost) and not math.isnan(static_cost)
