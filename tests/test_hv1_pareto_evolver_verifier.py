"""Behavioral tests for fractalpus.rsi.pareto_evolver_verifier."""

from __future__ import annotations

import math

import pytest

from fractalpus.rsi.pareto_evolver_verifier import (
    verify_candidate_promotion,
    verify_frontier,
    verify_frontier_transition,
)


def test_verify_frontier_accepts_valid_non_dominated_frontier() -> None:
    frontier = [
        {"id": "a", "accuracy": 0.95, "latency_ms": 120.0, "hash": "h1"},
        {"id": "b", "accuracy": 0.90, "latency_ms": 80.0, "hash": "h2"},
    ]
    report = verify_frontier(
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
        hash_key="hash",
        required_fields=("id", "hash"),
    )
    assert report.ok is True
    assert report.frontier_size == 2
    assert report.findings == ()
    assert len(report.frontier_digest) == 64


def test_verify_frontier_flags_dominated_entry() -> None:
    frontier = [
        {"id": "best", "accuracy": 0.95, "latency_ms": 80.0},
        {"id": "worse", "accuracy": 0.90, "latency_ms": 100.0},
    ]
    report = verify_frontier(
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
    )
    assert report.ok is False
    codes = {f.code for f in report.findings}
    assert "dominated_frontier_entry" in codes


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, "0.9"])
def test_verify_frontier_rejects_non_finite_and_bad_metric_types(bad_val: object) -> None:
    frontier = [{"id": "a", "accuracy": bad_val, "latency_ms": 100.0}]
    report = verify_frontier(
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
    )
    assert report.ok is False
    assert any(f.code == "non_finite_metric" for f in report.findings)


def test_verify_frontier_rejects_duplicate_ids_and_hashes() -> None:
    frontier = [
        {"id": "dup", "accuracy": 0.95, "latency_ms": 120.0, "hash": "same"},
        {"id": "dup", "accuracy": 0.90, "latency_ms": 80.0, "hash": "same"},
    ]
    report = verify_frontier(
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
        hash_key="hash",
    )
    assert report.ok is False
    codes = {f.code for f in report.findings}
    assert "duplicate_id" in codes
    assert "duplicate_hash" in codes


def test_verify_frontier_rejects_missing_required_fields_and_empty_keys() -> None:
    empty_keys = verify_frontier([{"id": "a", "accuracy": 0.9}], objective_keys=())
    assert empty_keys.ok is False
    assert any(f.code == "empty_objective_keys" for f in empty_keys.findings)

    missing_req = verify_frontier(
        [{"id": "a", "accuracy": 0.9}],
        objective_keys=("accuracy",),
        required_fields=("owner",),
    )
    assert missing_req.ok is False
    assert any(f.code == "missing_required_field" for f in missing_req.findings)


def test_verify_candidate_promotion_rejects_dominated_candidate() -> None:
    frontier = [
        {"id": "a", "accuracy": 0.95, "latency_ms": 80.0},
    ]
    candidate = {"id": "c", "accuracy": 0.90, "latency_ms": 100.0}
    res = verify_candidate_promotion(
        candidate,
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
    )
    assert res.allowed is False
    assert res.dominated_by == ("a",)
    assert any(f.code == "candidate_dominated" for f in res.findings)


def test_verify_candidate_promotion_allows_dominating_candidate() -> None:
    frontier = [
        {"id": "a", "accuracy": 0.90, "latency_ms": 100.0},
    ]
    candidate = {"id": "c", "accuracy": 0.96, "latency_ms": 75.0}
    res = verify_candidate_promotion(
        candidate,
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
        protected_keys=("accuracy", "latency_ms"),
    )
    assert res.allowed is True
    assert res.dominated_by == ()
    assert res.domination_targets == ("a",)
    assert res.regressed_protected_keys == ()


def test_verify_candidate_promotion_rejects_protected_metric_regression() -> None:
    frontier = [
        {"id": "a", "accuracy": 0.95, "latency_ms": 120.0},
    ]
    candidate = {"id": "c", "accuracy": 0.92, "latency_ms": 60.0}
    res = verify_candidate_promotion(
        candidate,
        frontier,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
        protected_keys=("accuracy",),
    )
    assert res.allowed is False
    assert res.regressed_protected_keys == ("accuracy",)
    assert any(f.code == "protected_metric_regression" for f in res.findings)


def test_verify_frontier_transition_accepts_monotonic_improvement() -> None:
    before = [
        {"id": "a", "accuracy": 0.90, "latency_ms": 120.0},
        {"id": "b", "accuracy": 0.85, "latency_ms": 80.0},
    ]
    after = [
        {"id": "a2", "accuracy": 0.94, "latency_ms": 110.0},
        {"id": "b", "accuracy": 0.85, "latency_ms": 80.0},
    ]
    report = verify_frontier_transition(
        before,
        after,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
        protected_keys=("accuracy", "latency_ms"),
    )
    assert report.ok is True
    assert report.findings == ()


def test_verify_frontier_transition_rejects_dropped_and_regressed_entry() -> None:
    before = [
        {"id": "a", "accuracy": 0.95, "latency_ms": 120.0},
    ]
    after = [
        {"id": "a_bad", "accuracy": 0.90, "latency_ms": 130.0},
    ]
    report = verify_frontier_transition(
        before,
        after,
        objective_keys=("accuracy", "latency_ms"),
        maximize={"accuracy": True, "latency_ms": False},
        protected_keys=("accuracy",),
    )
    assert report.ok is False
    codes = {f.code for f in report.findings}
    assert "non_monotonic_frontier_regression" in codes
    assert "after_entry_dominated_by_before" in codes
    assert "transition_protected_regression" in codes


def test_rsi_package_and_cli_organs_entrypoint_wire_pareto_evolver_verifier(
    tmp_path: object,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    from pathlib import Path

    import fractalpus.rsi as rsi_pkg
    from fractalpus.rsi.cli import main as rsi_main

    assert rsi_pkg.verify_frontier is verify_frontier
    assert rsi_pkg.pareto_evolver_verifier.verify_frontier is verify_frontier

    exit_code = rsi_main(["organs", "--repo-root", str(Path(str(tmp_path))), "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    entry = next(o for o in payload["organs"] if o["name"] == "pareto_evolver_verifier")
    assert entry["status"] == "ready"
    summary = entry["summary"]
    assert summary["schema_version"] == "fractalpus.rsi.pareto_evolver_verifier.v1"
    assert summary["sample_ok"] is True
    assert summary["frontier_size"] == 1
    assert len(summary["frontier_digest"]) == 64


def test_consolidation_overlay_evolver_uses_pareto_evolver_verifier() -> None:
    from fractalpus.consolidation.overlay_evolver import (
        verify_overlay_frontier_promotion,
    )

    res = verify_overlay_frontier_promotion(
        {"id": "cand-v2", "aggregate_pass_rate": 0.96, "latency_ms": 80.0},
        [{"id": "base-v1", "aggregate_pass_rate": 0.92, "latency_ms": 100.0}],
        objective_keys=("aggregate_pass_rate", "latency_ms"),
        maximize={"aggregate_pass_rate": True, "latency_ms": False},
        protected_keys=("aggregate_pass_rate",),
    )
    assert res.allowed is True
    assert res.domination_targets == ("base-v1",)
    assert res.regressed_protected_keys == ()
