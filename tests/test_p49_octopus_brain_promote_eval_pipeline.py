"""Tests for the Octopus Brain Promotion Gate and Neural Mesh Eval-Release Pipeline."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.octopus_brain.promote_gate import (
    PROMOTION_RECEIPT_SCHEMA_VERSION,
    evaluate_holdout_promotion_gate,
    shadow_verify_and_promote,
)
from fractalpus.octopus_mesh.eval_release_pipeline import (
    arm_eval_release_pipeline_session_start,
    run_promotion_eval_release_pipeline,
)

_WINNING_BASELINE = [0.60, 0.62, 0.58, 0.61, 0.59, 0.63, 0.60, 0.61]
_WINNING_CANDIDATE = [0.78, 0.80, 0.77, 0.79, 0.76, 0.81, 0.78, 0.80]
_PASSING_INVARIANTS = {
    "no_secret_leak": True,
    "latency_budget": {
        "passed": True,
        "baseline": 120.0,
        "candidate": 95.0,
        "higher_is_better": False,
    },
}


def test_holdout_win_promotes_and_persists_auditable_receipt(tmp_path: Path) -> None:
    result = evaluate_holdout_promotion_gate(
        {"candidate_id": "policy-holdout-win", "version": "1.0.0"},
        tmp_path,
        holdout_baseline=_WINNING_BASELINE,
        holdout_candidate=_WINNING_CANDIDATE,
        safety_invariants=_PASSING_INVARIANTS,
        emit_telemetry=False,
    )

    assert result["decision"] == "PROMOTE"
    assert result["status"] == "promoted"
    assert result["promoted"] is True
    assert result["schema_version"] == PROMOTION_RECEIPT_SCHEMA_VERSION
    assert result["schema_version"] == "octopus_promotion_receipt.v1"

    receipt_path = Path(result["receipt_path"])
    assert receipt_path.exists()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == "octopus_promotion_receipt.v1"
    assert persisted["decision"] == "PROMOTE"
    assert persisted["receipt_sha256"] == result["receipt_sha256"]

    ledger_path = Path(result["ledger_path"])
    assert ledger_path.exists()
    ledger_entries = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        entry.get("receipt_sha256") == result["receipt_sha256"]
        for entry in ledger_entries
    )


def test_safety_invariant_regression_deterministically_rejects(tmp_path: Path) -> None:
    regressing_invariants = [
        {"name": "no_secret_leak", "passed": True},
        {"name": "sandbox_confinement", "passed": False},
    ]
    result = evaluate_holdout_promotion_gate(
        {"candidate_id": "policy-safety-regression", "version": "1.0.1"},
        tmp_path,
        holdout_baseline=_WINNING_BASELINE,
        holdout_candidate=_WINNING_CANDIDATE,
        safety_invariants=regressing_invariants,
        emit_telemetry=False,
    )

    assert result["decision"] == "REJECT"
    assert result["status"] == "rejected"
    assert result["promoted"] is False
    assert result["safety_check"]["ok"] is False
    assert result["reject_reasons"]

    receipt_path = Path(result["receipt_path"])
    assert receipt_path.exists()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["decision"] == "REJECT"


def test_insufficient_holdout_samples_and_statistical_failure_reject(
    tmp_path: Path,
) -> None:
    too_few = evaluate_holdout_promotion_gate(
        {"candidate_id": "policy-too-few-samples"},
        tmp_path,
        holdout_baseline=[0.50, 0.55],
        holdout_candidate=[0.90, 0.95],
        safety_invariants=_PASSING_INVARIANTS,
        min_samples=5,
        emit_telemetry=False,
    )
    assert too_few["decision"] == "REJECT"
    assert too_few["promoted"] is False
    assert too_few["holdout_check"]["ok"] is False

    flat_or_worse = evaluate_holdout_promotion_gate(
        {"candidate_id": "policy-flat-negative"},
        tmp_path,
        holdout_baseline=[0.75, 0.76, 0.74, 0.75, 0.77, 0.75, 0.76, 0.74],
        holdout_candidate=[0.72, 0.74, 0.74, 0.73, 0.75, 0.74, 0.73, 0.74],
        safety_invariants=_PASSING_INVARIANTS,
        min_samples=5,
        emit_telemetry=False,
    )
    assert flat_or_worse["decision"] == "REJECT"
    assert flat_or_worse["promoted"] is False
    assert flat_or_worse["holdout_check"]["statistically_verified"] is False


def test_eval_release_pipeline_promotes_and_rejects_with_ledger_receipts(
    tmp_path: Path,
) -> None:
    winning_spec = {
        "candidate": {"candidate_id": "mesh-policy-win", "version": "2.0.0"},
        "holdout_baseline": _WINNING_BASELINE,
        "holdout_candidate": _WINNING_CANDIDATE,
        "safety_invariants": _PASSING_INVARIANTS,
    }
    win_result = run_promotion_eval_release_pipeline(
        winning_spec,
        repo_root=tmp_path,
        options={"emit_telemetry": False},
    )
    assert win_result["ok"] is True
    assert win_result["decision"] == "PROMOTE"
    assert win_result["outcome_label"] == "SOUND"
    assert Path(win_result["receipt_path"]).exists()
    assert Path(win_result["ledger_path"]).exists()
    assert win_result["ledger_events"]

    regressing_spec = {
        "candidate": {"candidate_id": "mesh-policy-reject", "version": "2.0.1"},
        "holdout_baseline": _WINNING_BASELINE,
        "holdout_candidate": _WINNING_CANDIDATE,
        "safety_invariants": {"no_secret_leak": False},
    }
    reject_result = run_promotion_eval_release_pipeline(
        regressing_spec,
        repo_root=tmp_path,
        options={"emit_telemetry": False},
    )
    assert reject_result["ok"] is False
    assert reject_result["decision"] == "REJECT"
    assert reject_result["outcome_label"] == "UNSOUND"
    assert reject_result["reject_reasons"]


def test_shadow_verify_and_promote_enforces_holdout_and_safety_gate(
    tmp_path: Path,
) -> None:
    winning_tool = {
        "candidate_id": "tool-sort-lines-pass",
        "kind": "tool",
        "side_effects": "pure",
        "transform": "sort_lines",
        "sample_input": {"text": "c\na\nb"},
        "holdout_evidence": {
            "baseline": _WINNING_BASELINE,
            "candidate": _WINNING_CANDIDATE,
        },
        "safety_invariants": _PASSING_INVARIANTS,
    }
    promoted = shadow_verify_and_promote(
        winning_tool,
        tmp_path,
        emit_telemetry=False,
    )
    assert promoted["status"] == "promoted"
    assert promoted["promotion_gate_receipt"]["decision"] == "PROMOTE"
    assert promoted["promotion_gate_receipt"]["promoted"] is True

    regressing_tool = {
        "candidate_id": "tool-sort-lines-regress",
        "kind": "tool",
        "side_effects": "pure",
        "transform": "sort_lines",
        "sample_input": {"text": "c\na\nb"},
        "holdout_evidence": {
            "baseline": _WINNING_BASELINE,
            "candidate": _WINNING_CANDIDATE,
        },
        "safety_invariants": {"deterministic_io": False},
    }
    rejected = shadow_verify_and_promote(
        regressing_tool,
        tmp_path,
        emit_telemetry=False,
    )
    assert rejected["status"] == "rejected"
    assert rejected["promotion_gate_receipt"]["decision"] == "REJECT"
    assert rejected["promotion_gate_receipt"]["promoted"] is False


def test_session_start_arming_includes_promotion_eval_pipeline(
    tmp_path: Path,
) -> None:
    result = arm_eval_release_pipeline_session_start(repo_root=tmp_path)
    assert result["armed"] is True
    assert result["pipelines"]["run_promotion_eval_release_pipeline"] is True
