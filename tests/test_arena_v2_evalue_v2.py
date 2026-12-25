"""Behavioral and mathematical invariant tests for Arena v2 E-Value Gate."""

from __future__ import annotations

import hashlib
import json
import random
import re

import pytest

from fractalpus.arena.singularity_arena import DomainSummary, ReleaseRunReceipt, TaskReceipt
from fractalpus.arena_v2.evalue_gate_v2 import (
    AxisSpec,
    ConfidenceSequence,
    GateDecision,
    MultiMetricEValueGateV2,
    PairedBettingMartingale,
    ingest_singularity_pair,
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def test_martingale_type1_error_control_under_aggressive_peeking() -> None:
    """Ville's inequality: false-promotion rate under H0 stays <= alpha with peeking every step."""
    alpha = 0.05
    threshold = 1.0 / alpha
    rng = random.Random(20260417)
    trials = 400
    horizon = 80
    false_promotions = 0

    for _ in range(trials):
        mg = PairedBettingMartingale(direction="higher_is_better", alpha=alpha, margin=0.0)
        crossed = False
        for _step in range(horizon):
            # Zero-mean bounded Rademacher/uniform mix under H0: E[d_t] = 0.
            d_t = rng.uniform(-1.0, 1.0)
            mg.update_delta(d_t)
            if mg.e_promote >= threshold:
                crossed = True
                break
        if crossed:
            false_promotions += 1

    empirical_fpr = false_promotions / trials
    assert empirical_fpr <= alpha, (
        f"Type-I error violated under optional peeking: {empirical_fpr:.4f} > {alpha}"
    )


def test_confidence_sequence_time_uniform_coverage() -> None:
    """True mean delta stays inside (lower, upper) simultaneously across the entire trajectory."""
    alpha = 0.05
    rng = random.Random(9001)
    trials = 200
    horizon = 80
    true_mu = 0.25
    covered_all_steps = 0

    for _ in range(trials):
        cs = ConfidenceSequence(alpha=alpha)
        always_inside = True
        prev_width = 2.0
        for _step in range(horizon):
            # Bounded in [-1, 1] with exact mean true_mu:
            # P(+1) = (1 + true_mu)/2, P(-1) = (1 - true_mu)/2
            d_t = 1.0 if rng.random() < 0.5 * (1.0 + true_mu) else -1.0
            state = cs.update(d_t)
            width = state.upper - state.lower
            assert width <= prev_width + 1e-12
            prev_width = width
            if not (state.lower <= true_mu <= state.upper):
                always_inside = False
        if always_inside:
            covered_all_steps += 1

    coverage = covered_all_steps / trials
    assert coverage >= 1.0 - alpha, (
        f"Time-uniform CS coverage {coverage:.4f} < {1.0 - alpha:.4f}"
    )


def test_gate_promotes_on_genuine_improvement() -> None:
    """Consistent improvement on quality with safe non-regression on all axes yields PROMOTE."""
    gate = MultiMetricEValueGateV2(alpha=0.05, alpha_spending="weighted")

    # Early step with 1 observation should CONTINUE, not prematurely promote.
    gate.update_pair(
        {
            "quality": 0.50,
            "latency": 120.0,
            "cost_per_task": 0.05,
            "anti_fossilization": 0.80,
            "visual_grounding": 0.80,
        },
        {
            "quality": 0.90,
            "latency": 115.0,
            "cost_per_task": 0.048,
            "anti_fossilization": 0.85,
            "visual_grounding": 0.85,
        },
    )
    early = gate.evaluate()
    assert early.decision == GateDecision.CONTINUE
    assert len(early.recommended_focus) >= 1

    # Feed strong paired improvements across all 5 canonical axes.
    verdict = early
    for _ in range(250):
        gate.update_pair(
            {
                "quality": 0.45,
                "latency": 150.0,
                "cost_per_task": 0.10,
                "anti_fossilization": 0.70,
                "visual_grounding": 0.70,
            },
            {
                "quality": 0.95,
                "latency": 110.0,
                "cost_per_task": 0.07,
                "anti_fossilization": 0.90,
                "visual_grounding": 0.90,
            },
        )
        verdict = gate.evaluate()
        if verdict.decision == GateDecision.PROMOTE:
            break

    assert verdict.decision == GateDecision.PROMOTE
    assert verdict.axes["quality"].promote_crossed is True
    assert all(not ax.regress_crossed for ax in verdict.axes.values())
    assert _HEX64_RE.match(verdict.receipt_sha256)


def test_gate_auto_reverts_when_single_axis_regresses_despite_quality_gain() -> None:
    """Fail-closed: sharp latency regression triggers AUTO_REVERT even when quality improves."""
    gate = MultiMetricEValueGateV2(alpha=0.05, alpha_spending="holm")
    verdict = None
    for _ in range(60):
        gate.update_pair(
            {
                "quality": 0.50,
                "latency": 100.0,
                "cost_per_task": 0.05,
                "anti_fossilization": 0.85,
                "visual_grounding": 0.85,
            },
            {
                "quality": 0.95,
                "latency": 500.0,  # severe regression (lower_is_better)
                "cost_per_task": 0.05,
                "anti_fossilization": 0.85,
                "visual_grounding": 0.85,
            },
        )
        verdict = gate.evaluate()
        if verdict.decision == GateDecision.AUTO_REVERT:
            break

    assert verdict is not None
    assert verdict.decision == GateDecision.AUTO_REVERT
    assert verdict.axes["latency"].regress_crossed is True


def test_custom_axis_and_hard_floor_auto_revert() -> None:
    """Caller-registered custom axes and hard floors fail closed immediately."""
    gate = MultiMetricEValueGateV2(alpha=0.05)
    gate.register_axis(
        AxisSpec(
            name="memory_mb",
            direction="lower_is_better",
            weight=1.0,
            primary=False,
            required=True,
            hard_floor=512.0,
        )
    )
    assert "memory_mb" in gate.axis_names
    gate.update_axis("memory_mb", baseline_val=200.0, candidate_val=600.0)
    verdict = gate.evaluate()
    assert verdict.decision == GateDecision.AUTO_REVERT
    assert verdict.axes["memory_mb"].hard_floor_violated is True


def _make_release_receipt(
    ref: str,
    sha: str,
    *,
    pass_pattern: list[bool],
    latency_ms: float,
    cost: float,
    critical_checks_ok: bool = True,
) -> ReleaseRunReceipt:
    d1_tasks = [
        TaskReceipt(
            task_id=f"d1_t{i}",
            domain=1,
            passed=pass_pattern[i % len(pass_pattern)],
            metrics={"cost_per_task": cost},
            wall_clock_ms=latency_ms,
        )
        for i in range(4)
    ]
    d2_tasks = [
        TaskReceipt(
            task_id=f"d2_t{i}",
            domain=2,
            passed=pass_pattern[i % len(pass_pattern)],
            metrics={"cost_per_task": cost, "anti_fossilization": 0.9},
            wall_clock_ms=latency_ms,
        )
        for i in range(4)
    ]
    d3_tasks = [
        TaskReceipt(
            task_id=f"d3_t{i}",
            domain=3,
            passed=pass_pattern[i % len(pass_pattern)],
            metrics={"cost_per_task": cost, "visual_grounding": 0.9},
            wall_clock_ms=latency_ms,
        )
        for i in range(4)
    ]
    domains = [
        DomainSummary(
            domain=1,
            tasks_total=len(d1_tasks),
            tasks_passed=sum(1 for t in d1_tasks if t.passed),
            pass_rate=sum(1 for t in d1_tasks if t.passed) / len(d1_tasks),
            total_wall_clock_ms=sum(t.wall_clock_ms for t in d1_tasks),
            tasks=d1_tasks,
        ),
        DomainSummary(
            domain=2,
            tasks_total=len(d2_tasks),
            tasks_passed=sum(1 for t in d2_tasks if t.passed),
            pass_rate=sum(1 for t in d2_tasks if t.passed) / len(d2_tasks),
            total_wall_clock_ms=sum(t.wall_clock_ms for t in d2_tasks),
            tasks=d2_tasks,
        ),
        DomainSummary(
            domain=3,
            tasks_total=len(d3_tasks),
            tasks_passed=sum(1 for t in d3_tasks if t.passed),
            pass_rate=sum(1 for t in d3_tasks if t.passed) / len(d3_tasks),
            total_wall_clock_ms=sum(t.wall_clock_ms for t in d3_tasks),
            tasks=d3_tasks,
        ),
    ]
    return ReleaseRunReceipt(
        schema_version="1.0",
        ref=ref,
        resolved_sha=sha,
        version="3.8.0",
        repo_root_mode="archive",
        evaluated_utc="2026-12-25T00:00:00.000Z",
        domains=domains,
        aggregate_pass_rate=sum(d.tasks_passed for d in domains) / 12.0,
        total_wall_clock_ms=sum(d.total_wall_clock_ms for d in domains),
        critical_checks_ok=critical_checks_ok,
    )


def test_singularity_arena_receipt_integration_and_sha256_integrity() -> None:
    """ingest_singularity_pair accepts ReleaseRunReceipt objects/dicts and hashes verdict."""
    base = _make_release_receipt(
        "v3.7.0", "a" * 40, pass_pattern=[True, False], latency_ms=120.0, cost=0.05
    )
    cand = _make_release_receipt(
        "v3.8.0", "b" * 40, pass_pattern=[True, True], latency_ms=100.0, cost=0.04
    )

    receipt = ingest_singularity_pair(base, cand.to_dict())
    assert receipt.decision in (GateDecision.PROMOTE, GateDecision.CONTINUE)
    assert receipt.axes["quality"].n == 12
    assert receipt.metadata["shared_tasks"] == 12
    assert _HEX64_RE.match(receipt.receipt_sha256)

    # Verify SHA-256 integrity matches canonical JSON of payload without receipt_sha256.
    as_dict = receipt.to_dict()
    recorded_sha = as_dict.pop("receipt_sha256")
    recomputed = hashlib.sha256(
        json.dumps(as_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    assert recorded_sha == recomputed

    # Critical check failure must fail closed to AUTO_REVERT.
    bad_cand = _make_release_receipt(
        "v3.8.0-bad",
        "c" * 40,
        pass_pattern=[True, True],
        latency_ms=100.0,
        cost=0.04,
        critical_checks_ok=False,
    )
    bad_receipt = ingest_singularity_pair(base, bad_cand)
    assert bad_receipt.decision == GateDecision.AUTO_REVERT
    assert "critical_checks_failed" in bad_receipt.reasons


def test_validation_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        PairedBettingMartingale(direction="sideways")
    with pytest.raises(ValueError):
        ConfidenceSequence(alpha=1.5)
    with pytest.raises(ValueError):
        MultiMetricEValueGateV2(alpha_spending="invalid")
