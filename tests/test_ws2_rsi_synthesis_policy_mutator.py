"""Behavioral tests for WS-2 (#7293): RSI anomaly synthesis, experiment harness & rollback-guarded policy mutator."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.rsi.anomaly_and_synthesis import (
    SMARTSCRIPT_3GEAR_SCHEMA,
    AdaptiveAnomalyDetector,
    ProposalSynthesizer,
    build_smartscript_3gear_gate,
)
from fractalpus.rsi.experiment import evaluate_policy_gate_experiment
from fractalpus.rsi.policy_mutator import (
    apply_policy_mutation_with_rollback,
    validate_mutator_repo_path,
)


def _valid_watch_backoff_source(base: float = 2.0) -> str:
    return (
        "def watch_backoff_seconds(stall_seconds, retry_count, compactions):\n"
        f"    return min(60.0, max({base:.1f}, float(stall_seconds) * 0.1 + retry_count))\n"
    )


def test_build_smartscript_3gear_gate_structure_and_validation() -> None:
    gate = build_smartscript_3gear_gate(
        s0_invariant="schema_and_ast_check",
        s1_confidence_threshold=0.75,
    )
    assert gate["schema_version"] == SMARTSCRIPT_3GEAR_SCHEMA
    assert gate["s0"]["gear"] == "S0"
    assert gate["s0"]["check"] == "schema_and_ast_check"
    assert gate["s1"]["gear"] == "S1"
    assert gate["s1"]["engine"] == "jev-1.16.0"
    assert gate["s1"]["confidence_threshold"] == 0.75
    assert gate["s2"]["gear"] == "S2"
    assert gate["s2"]["engine"] == "deepseek-v4.1-flash-1214:floor"

    with pytest.raises(ValueError, match="s1_confidence_threshold"):
        build_smartscript_3gear_gate(s1_confidence_threshold=1.5)
    with pytest.raises(ValueError, match="s1_confidence_threshold"):
        build_smartscript_3gear_gate(s1_confidence_threshold=float("nan"))


def test_proposal_synthesizer_emits_3gear_provenance_reason_and_expiry(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    detector = AdaptiveAnomalyDetector(
        warmup_min_samples=100,
        min_count_floor=3,
        fallback_rate_threshold=3,
        window_seconds=60.0,
        cooldown_seconds=60.0,
        clock=lambda: now,
    )
    assert detector.observe("retry_spike", timestamp=now) is None
    assert detector.observe("retry_spike", timestamp=now + 1) is None
    event = detector.observe("retry_spike", timestamp=now + 2)
    assert event is not None
    assert event.baseline_mode == "fallback"

    synth = ProposalSynthesizer(tmp_path, ops_dir=tmp_path / ".ops", ttl_seconds=3600.0)
    prop_path = synth.synthesize(
        "retry_policy_gate",
        event,
        recommendation="tighten backoff floor",
        reason="repeated retry spikes in warmup window",
        provenance={"wave": "ws2_7293"},
    )
    assert prop_path.is_file()
    payload = json.loads(prop_path.read_text(encoding="utf-8"))
    assert payload["advisory_only"] is True
    assert payload["auto_commit"] is False
    assert payload["symbol"] == "retry_policy_gate"
    assert payload["reason"] == "repeated retry spikes in warmup window"
    assert payload["expires_at"] > payload["created_at"]
    assert payload["provenance"]["wave"] == "ws2_7293"
    assert payload["provenance"]["event_type"] == "retry_spike"
    assert payload["smartscript_gate"]["schema_version"] == SMARTSCRIPT_3GEAR_SCHEMA
    assert payload["smartscript_gate"]["s0"]["gear"] == "S0"
    assert payload["smartscript_gate"]["s1"]["gear"] == "S1"
    assert payload["smartscript_gate"]["s2"]["gear"] == "S2"

    # Dedup returns same active proposal path
    dedup_path = synth.synthesize(
        "retry_policy_gate",
        event,
        recommendation="tighten backoff floor",
    )
    assert dedup_path == prop_path

    # Rejects malformed anomaly type cleanly
    with pytest.raises(ValueError, match="anomaly must be AnomalyEvent or dict"):
        synth.synthesize("retry_policy_gate", "not-an-anomaly")  # type: ignore[arg-type]


def test_evaluate_policy_gate_experiment_verdicts_and_zero_silent_fallback() -> None:
    improved = evaluate_policy_gate_experiment(
        before_metrics={"pass_rate": 0.70, "latency_s": 10.0},
        after_metrics={"pass_rate": 0.85, "latency_s": 8.0},
        higher_is_better=["pass_rate"],
    )
    assert improved["verdict"] == "PROMOTE"
    assert improved["passed"] is True
    assert improved["deltas"]["pass_rate"] == pytest.approx(0.15)
    assert improved["deltas"]["latency_s"] == pytest.approx(2.0)

    regressed = evaluate_policy_gate_experiment(
        before_metrics={"pass_rate": 0.85, "latency_s": 8.0},
        after_metrics={"pass_rate": 0.70, "latency_s": 8.0},
        higher_is_better=["pass_rate"],
    )
    assert regressed["verdict"] == "REJECT"
    assert regressed["passed"] is False
    assert "pass_rate" in regressed["reason"]

    timed_out = evaluate_policy_gate_experiment(
        before_metrics={"pass_rate": 0.50},
        after_metrics={"pass_rate": 0.99},
        timed_out=True,
    )
    assert timed_out["verdict"] == "REJECT"
    assert timed_out["passed"] is False
    assert timed_out["reason"] == "experiment_timed_out"

    failed = evaluate_policy_gate_experiment(
        before_metrics={"pass_rate": 0.50},
        after_metrics={"pass_rate": 0.99},
        checks_failed=True,
    )
    assert failed["verdict"] == "REJECT"
    assert failed["passed"] is False
    assert failed["reason"] == "experiment_checks_failed"

    no_overlap = evaluate_policy_gate_experiment(
        before_metrics={"a": 1.0},
        after_metrics={"b": 2.0},
    )
    assert no_overlap["verdict"] == "INCONCLUSIVE"
    assert no_overlap["passed"] is False


def test_apply_policy_mutation_with_rollback_atomic_and_idempotent(tmp_path: Path) -> None:
    target = tmp_path / "policy" / "watch_backoff.py"
    target.parent.mkdir(parents=True)
    initial = _valid_watch_backoff_source(base=1.0)
    target.write_text(initial, encoding="utf-8")

    # Idempotent noop when content is unchanged
    noop = apply_policy_mutation_with_rollback(
        target,
        initial,
        verify_fn=lambda _p: {"ok": True},
        expected_fn="watch_backoff_seconds",
    )
    assert noop.status == "noop_idempotent"
    assert noop.applied is False
    assert noop.rolled_back is False
    assert noop.verified is True

    # Valid mutation applies atomically
    updated = _valid_watch_backoff_source(base=3.0)
    applied = apply_policy_mutation_with_rollback(
        target,
        updated,
        verify_fn=lambda p: {"ok": "3.0" in p.read_text(encoding="utf-8")},
        expected_fn="watch_backoff_seconds",
    )
    assert applied.status == "applied"
    assert applied.applied is True
    assert applied.rolled_back is False
    assert applied.verified is True
    assert target.read_text(encoding="utf-8") == updated

    # Verification failure rolls back to exact snapshot
    regressed_src = _valid_watch_backoff_source(base=5.0)
    rolled_back = apply_policy_mutation_with_rollback(
        target,
        regressed_src,
        verify_fn=lambda _p: {"ok": False, "reason": "regression_detected"},
        expected_fn="watch_backoff_seconds",
    )
    assert rolled_back.status == "rolled_back"
    assert rolled_back.applied is False
    assert rolled_back.rolled_back is True
    assert rolled_back.verified is False
    assert rolled_back.reason == "regression_detected"
    assert target.read_text(encoding="utf-8") == updated

    # Timeout rolls back (never falsely passes)
    timed_out = apply_policy_mutation_with_rollback(
        target,
        regressed_src,
        verify_fn=lambda _p: {"ok": True, "timed_out": True},
        expected_fn="watch_backoff_seconds",
    )
    assert timed_out.status == "rolled_back"
    assert timed_out.rolled_back is True
    assert timed_out.reason == "verify_timed_out"
    assert target.read_text(encoding="utf-8") == updated

    # Exception during verification rolls back
    def _boom(_p: Path) -> bool:
        raise RuntimeError("boom")

    errored = apply_policy_mutation_with_rollback(
        target,
        regressed_src,
        verify_fn=_boom,
        expected_fn="watch_backoff_seconds",
    )
    assert errored.status == "rolled_back"
    assert errored.rolled_back is True
    assert target.read_text(encoding="utf-8") == updated


def test_apply_policy_mutation_rejects_invalid_ast_and_hygiene_paths(tmp_path: Path) -> None:
    target = tmp_path / "policy" / "bad.py"
    rejected_ast = apply_policy_mutation_with_rollback(
        target,
        "import os\ndef watch_backoff_seconds(a, b, c):\n    return 1\n",
        verify_fn=lambda _p: True,
        expected_fn="watch_backoff_seconds",
    )
    assert rejected_ast.status == "rejected"
    assert rejected_ast.applied is False
    assert not target.exists()

    # Empty / NUL path rejected
    assert apply_policy_mutation_with_rollback(
        "",
        _valid_watch_backoff_source(),
        verify_fn=lambda _p: True,
    ).status == "rejected"
    assert apply_policy_mutation_with_rollback(
        "bad\x00path.py",
        _valid_watch_backoff_source(),
        verify_fn=lambda _p: True,
    ).status == "rejected"

    # Non-git directory rejected cleanly by validate_mutator_repo_path
    assert validate_mutator_repo_path(tmp_path, require_git=True)["valid"] is False
    assert validate_mutator_repo_path(None)["valid"] is False
