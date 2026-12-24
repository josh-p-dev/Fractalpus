"""Tests for fractalpus.conformal_gate."""

from __future__ import annotations

import json
import math
from pathlib import Path
import random

import pytest

from fractalpus.conformal_gate import (
    FAIL_CLOSED_JEV_STATUSES,
    RISK_TIERS,
    ConformalDecision,
    ConformalGate,
)


def test_parameter_validation_and_unknown_tier() -> None:
    with pytest.raises(ValueError):
        ConformalGate(alpha_min=0.0)
    with pytest.raises(ValueError):
        ConformalGate(alpha_max=1.0)
    with pytest.raises(ValueError):
        ConformalGate(alpha_min=0.2, alpha_target=0.1, alpha_max=0.5)
    with pytest.raises(ValueError):
        ConformalGate(gamma=0.0)
    with pytest.raises(ValueError):
        ConformalGate(window_size=0)
    with pytest.raises(ValueError):
        ConformalGate(n_min=0)
    with pytest.raises(ValueError):
        ConformalGate(alpha_target=math.nan)
    with pytest.raises(ValueError):
        ConformalGate(per_tier_alpha_target={"unknown": 0.1})

    gate = ConformalGate()
    with pytest.raises(ValueError):
        gate.threshold_for("not_a_tier")
    with pytest.raises(ValueError):
        gate.evaluate("not_a_tier", 0.2)
    with pytest.raises(ValueError):
        gate.update("not_a_tier", 0.2, False)


def test_cold_start_fail_closed() -> None:
    gate = ConformalGate(n_min=5)
    for i in range(4):
        d = gate.evaluate("unit_fix", 0.1)
        assert isinstance(d, ConformalDecision)
        assert d.should_escalate is True
        assert d.escalation_reason == "cold_start"
        assert d.threshold is None
        assert d.n_samples == i
        gate.update("unit_fix", 0.1 + i * 0.05, False)

    assert gate.threshold_for("unit_fix") is None
    gate.update("unit_fix", 0.3, False)
    assert gate.threshold_for("unit_fix") is not None


@pytest.mark.parametrize("bad_status", sorted(FAIL_CLOSED_JEV_STATUSES))
def test_fail_closed_jev_status(bad_status: str) -> None:
    gate = ConformalGate(n_min=3)
    for s in (0.1, 0.2, 0.3):
        gate.update("docs_lint", s, False)
    decision = gate.evaluate("docs_lint", 0.05, jev_status=bad_status)
    assert decision.should_escalate is True
    assert decision.escalation_reason == f"jev_status_{bad_status}"
    assert decision.jev_status == bad_status


@pytest.mark.parametrize("bad_score", [True, False, math.nan, math.inf, -math.inf])
def test_non_finite_and_bool_scores(bad_score: float | bool) -> None:
    gate = ConformalGate(n_min=3)
    for s in (0.1, 0.2, 0.3):
        gate.update("unit_fix", s, False)
    decision = gate.evaluate("unit_fix", bad_score)  # type: ignore[arg-type]
    assert decision.should_escalate is True
    assert decision.escalation_reason == "invalid_score"
    with pytest.raises(ValueError):
        gate.update("unit_fix", bad_score, False)  # type: ignore[arg-type]


def test_within_bound_vs_exceeds_threshold() -> None:
    gate = ConformalGate(n_min=5, alpha_target=0.10, gamma=0.01)
    for s in (0.1, 0.2, 0.3, 0.4, 0.5):
        gate.update("cul_ui", s, False)

    threshold = gate.threshold_for("cul_ui")
    assert threshold is not None

    ok_dec = gate.evaluate("cul_ui", threshold)
    assert ok_dec.should_escalate is False
    assert ok_dec.escalation_reason == "within_conformal_bound"

    hi_dec = gate.evaluate("cul_ui", threshold + 0.01)
    assert hi_dec.should_escalate is True
    assert hi_dec.escalation_reason == "nonconformity_exceeds_threshold"


def test_aci_drift_adaptation_and_clipping() -> None:
    gate = ConformalGate(
        alpha_target=0.10,
        gamma=0.10,
        alpha_min=0.02,
        alpha_max=0.40,
        n_min=5,
    )
    scores = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
    for s in scores:
        gate.update("unit_fix", s, False)

    alpha_after_success = gate.evaluate("unit_fix", 0.1).alpha
    assert alpha_after_success > 0.10
    thresh_tight = gate.threshold_for("unit_fix")
    assert thresh_tight is not None

    # Repeated errors should push alpha down to alpha_min and raise threshold.
    for _ in range(20):
        gate.update("unit_fix", 0.9, True)
    alpha_after_errors = gate.evaluate("unit_fix", 0.1).alpha
    assert alpha_after_errors == pytest.approx(0.02)
    thresh_loose = gate.threshold_for("unit_fix")
    assert thresh_loose is not None
    assert thresh_loose >= thresh_tight

    # Repeated successes should push alpha up to alpha_max.
    for _ in range(80):
        gate.update("unit_fix", 0.2, False)
    assert gate.evaluate("unit_fix", 0.1).alpha == pytest.approx(0.40)


def test_per_subgroup_isolation() -> None:
    gate = ConformalGate(n_min=3)
    for _ in range(10):
        gate.update("docs_lint", 0.2, False)
    assert gate.threshold_for("docs_lint") is not None
    for other in RISK_TIERS:
        if other != "docs_lint":
            assert gate.threshold_for(other) is None
            assert gate.evaluate(other, 0.1).escalation_reason == "cold_start"


def test_atomic_save_load_roundtrip(tmp_path: Path) -> None:
    gate = ConformalGate(alpha_target=0.12, gamma=0.04, n_min=4)
    for s, err in ((0.1, False), (0.3, False), (0.5, True), (0.2, False)):
        gate.update("core_bus_hooks_security", s, err)

    path = tmp_path / "state" / "conformal_gate.json"
    saved = gate.save(path)
    assert saved == path
    assert path.exists()

    loaded = ConformalGate.load(path)
    assert loaded.state_dict() == gate.state_dict()
    assert loaded.evaluate("core_bus_hooks_security", 0.25) == gate.evaluate(
        "core_bus_hooks_security", 0.25
    )


def test_ingest_jsonl_outcomes_receipts_and_malformed(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "jev_outcomes.jsonl"
    rows = [
        json.dumps({"risk_tier": "docs_lint", "nonconformity_score": 0.15, "is_error": False}),
        json.dumps({"risk_tier": "unit_fix", "confidence": 0.80, "outcome": "pass"}),
        json.dumps({"risk_tier": "unit_fix", "score": 0.20, "label": "failed"}),
        # Receipt-only row without ground-truth outcome -> skipped
        json.dumps({"risk_tier": "unit_fix", "nonconformity_score": 0.10}),
        # Unknown tier -> skipped
        json.dumps({"risk_tier": "mystery", "nonconformity_score": 0.10, "is_error": False}),
        # Malformed JSON -> malformed
        "{not valid json",
        # Empty line ignored
        "",
    ]
    jsonl_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    gate = ConformalGate(n_min=2)
    counts = gate.ingest_jsonl(jsonl_path)
    assert counts == {"ingested": 3, "skipped": 2, "malformed": 1}
    assert gate.threshold_for("unit_fix") is not None
    assert gate.threshold_for("docs_lint") is None


def test_empirical_miscoverage_stationary_and_shifted() -> None:
    rng = random.Random(42)
    alpha_target = 0.10
    gate = ConformalGate(
        alpha_target=alpha_target,
        gamma=0.05,
        window_size=100,
        n_min=20,
    )

    # Stationary phase
    errors_stat = 0
    n_stat = 200
    for i in range(n_stat):
        score = rng.uniform(0.0, 1.0)
        dec = gate.evaluate("unit_fix", score)
        is_error = dec.should_escalate is False and score > 0.90
        if i >= 20 and is_error:
            errors_stat += 1
        gate.update("unit_fix", score, is_error)
    assert errors_stat / (n_stat - 20) <= alpha_target + 0.10

    # Distribution-shifted phase (higher nonconformity scores)
    errors_shift = 0
    n_shift = 200
    for _ in range(n_shift):
        score = rng.uniform(0.4, 1.4)
        dec = gate.evaluate("unit_fix", score)
        is_error = dec.should_escalate is False and score > 1.25
        if is_error:
            errors_shift += 1
        gate.update("unit_fix", score, is_error)
    assert errors_shift / n_shift <= alpha_target + 0.10
