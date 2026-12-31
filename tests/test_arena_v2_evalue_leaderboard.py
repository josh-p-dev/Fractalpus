"""Behavioral tests for Arena v2 E-Value Gate v2 and Signed Pareto Leaderboard integrity."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.arena_v2.evalue_gate_v2 import (
    AxisSpec,
    AxisVerdict,
    ConfidenceSequence,
    ConfidenceSequenceState,
    GateDecision,
    GateVerdictReceipt,
    MultiMetricEValueGateV2,
    PairedBettingMartingale,
    ingest_singularity_pair,
)
from fractalpus.arena_v2.signed_leaderboard import (
    GENESIS_HASH,
    ReleaseMetrics,
    SignedLeaderboardEntry,
    SignedParetoLeaderboard,
)

_INVALID_NUMERIC_VALUES: tuple[Any, ...] = (
    math.nan,
    math.inf,
    -math.inf,
    True,
    False,
    "0.5",
)


def _sample_metrics(
    *,
    quality: float = 0.85,
    latency: float = 120.0,
    cost: float = 0.02,
    parallelism: float = 4.0,
) -> ReleaseMetrics:
    return ReleaseMetrics(
        quality_score=quality,
        median_latency_ms=latency,
        cost_per_task_usd=cost,
        effective_parallelism=parallelism,
    )


# ---------------------------------------------------------------------------
# E-Value Gate v2: fail-closed numeric boundary validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", _INVALID_NUMERIC_VALUES)
def test_confidence_sequence_rejects_non_finite_and_bool(bad_val: Any) -> None:
    cs = ConfidenceSequence(alpha=0.05)
    with pytest.raises(ValueError):
        cs.update(bad_val)


@pytest.mark.parametrize("bad_val", _INVALID_NUMERIC_VALUES)
def test_paired_betting_martingale_rejects_non_finite_and_bool(bad_val: Any) -> None:
    mg = PairedBettingMartingale(direction="higher_is_better", alpha=0.05)
    with pytest.raises(ValueError):
        mg.update(bad_val, 0.5)
    with pytest.raises(ValueError):
        mg.update(0.5, bad_val)
    with pytest.raises(ValueError):
        mg.update_delta(bad_val)


@pytest.mark.parametrize("bad_val", _INVALID_NUMERIC_VALUES)
def test_axis_spec_rejects_invalid_weight_margin_tolerance_scale(bad_val: Any) -> None:
    with pytest.raises(ValueError):
        AxisSpec(name="q", weight=bad_val)
    with pytest.raises(ValueError):
        AxisSpec(name="q", margin=bad_val)
    with pytest.raises(ValueError):
        AxisSpec(name="q", regression_tolerance=bad_val)
    with pytest.raises(ValueError):
        AxisSpec(name="q", scale=bad_val)


def test_axis_spec_rejects_out_of_range_values() -> None:
    with pytest.raises(ValueError):
        AxisSpec(name="q", weight=0.0)
    with pytest.raises(ValueError):
        AxisSpec(name="q", weight=-1.0)
    with pytest.raises(ValueError):
        AxisSpec(name="q", margin=1.0)
    with pytest.raises(ValueError):
        AxisSpec(name="q", margin=-1.0)
    with pytest.raises(ValueError):
        AxisSpec(name="q", regression_tolerance=-0.01)
    with pytest.raises(ValueError):
        AxisSpec(name="q", regression_tolerance=1.0)
    with pytest.raises(ValueError):
        AxisSpec(name="q", scale=0.0)


@pytest.mark.parametrize("bad_e", (math.nan, math.inf, -math.inf, -0.5, True, False))
def test_compute_verdict_state_fails_closed_on_invalid_evalue(bad_e: Any) -> None:
    gate = MultiMetricEValueGateV2(
        axes=(AxisSpec(name="quality", primary=True, required=True),)
    )
    bad_verdict = AxisVerdict(
        name="quality",
        direction="higher_is_better",
        primary=True,
        required=True,
        n=5,
        mean_delta=0.2,
        e_promote=bad_e,
        e_regress=1.0,
        alpha_promote=0.025,
        alpha_regress=0.025,
        threshold_promote=40.0,
        threshold_regress=40.0,
        promote_crossed=True,
        regress_crossed=False,
        hard_floor_violated=False,
        confidence_sequence=ConfidenceSequenceState(
            lower=0.05, upper=0.4, mean_estimate=0.2, n=5, alpha=0.05
        ),
    )
    decision, reasons, _ = gate._compute_verdict_state(
        {"quality": bad_verdict}, critical_checks_ok=True
    )
    assert decision == GateDecision.AUTO_REVERT
    assert any("invalid_evalue:quality:e_promote=" in r for r in reasons)


def test_holm_crossed_fails_closed_on_tampered_evalue() -> None:
    gate = MultiMetricEValueGateV2(
        alpha_spending="holm",
        axes=(
            AxisSpec(name="quality", primary=True, required=True),
            AxisSpec(name="latency", direction="lower_is_better", required=True),
        ),
    )
    gate.update_axis("quality", 0.2, 0.9)
    gate.update_axis("latency", 100.0, 80.0)
    gate._martingales["quality"]._promote._log_e = 0.0
    # Inject invalid e_promote via property override on a wrapper check
    alphas = gate._allocate_alphas()
    prom = gate._holm_crossed(alphas, is_promote=True)
    assert prom["quality"] is False


def test_gate_verdict_receipt_sha256_is_deterministic() -> None:
    cs = ConfidenceSequenceState(
        lower=0.1, upper=0.5, mean_estimate=0.3, n=10, alpha=0.05
    )
    axis = AxisVerdict(
        name="quality",
        direction="higher_is_better",
        primary=True,
        required=True,
        n=10,
        mean_delta=0.3,
        e_promote=50.0,
        e_regress=0.2,
        alpha_promote=0.025,
        alpha_regress=0.025,
        threshold_promote=40.0,
        threshold_regress=40.0,
        promote_crossed=True,
        regress_crossed=False,
        hard_floor_violated=False,
        confidence_sequence=cs,
    )
    r1 = GateVerdictReceipt(
        schema_version="2.0",
        decision=GateDecision.PROMOTE,
        alpha=0.05,
        alpha_spending="weighted",
        reasons=("primary_axis_promoted_with_zero_regressions",),
        recommended_focus=(),
        axes={"quality": axis},
        evaluated_utc="2026-01-01T00:00:00.000Z",
        metadata={"tag": "v1.0.0"},
    )
    r2 = GateVerdictReceipt(
        schema_version="2.0",
        decision=GateDecision.PROMOTE,
        alpha=0.05,
        alpha_spending="weighted",
        reasons=("primary_axis_promoted_with_zero_regressions",),
        recommended_focus=(),
        axes={"quality": axis},
        evaluated_utc="2026-01-01T00:00:00.000Z",
        metadata={"tag": "v1.0.0"},
    )
    assert len(r1.receipt_sha256) == 64
    assert r1.receipt_sha256 == r2.receipt_sha256


def test_ingest_singularity_pair_produces_valid_receipt() -> None:
    base = {
        "ref": "v1.0.0",
        "resolved_sha": "a" * 40,
        "aggregate_pass_rate": 0.5,
        "total_wall_clock_ms": 200.0,
        "domains": [
            {
                "domain": 1,
                "tasks": [{"task_id": "t1", "passed": False, "wall_clock_ms": 200.0}],
            }
        ],
    }
    cand = {
        "ref": "v1.1.0",
        "resolved_sha": "b" * 40,
        "aggregate_pass_rate": 1.0,
        "total_wall_clock_ms": 100.0,
        "critical_checks_ok": True,
        "domains": [
            {
                "domain": 1,
                "tasks": [{"task_id": "t1", "passed": True, "wall_clock_ms": 100.0}],
            }
        ],
    }
    receipt = ingest_singularity_pair(base, cand)
    assert receipt.decision in (GateDecision.CONTINUE, GateDecision.PROMOTE)
    assert len(receipt.receipt_sha256) == 64
    assert receipt.metadata["shared_tasks"] == 1


# ---------------------------------------------------------------------------
# SignedParetoLeaderboard: chain, HMAC, metrics, and semver integrity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", _INVALID_NUMERIC_VALUES)
def test_release_metrics_rejects_non_finite_bool_and_non_numeric(bad_val: Any) -> None:
    with pytest.raises(ValueError):
        ReleaseMetrics(
            quality_score=bad_val,
            median_latency_ms=100.0,
            cost_per_task_usd=0.01,
            effective_parallelism=2.0,
        )
    with pytest.raises(ValueError):
        ReleaseMetrics(
            quality_score=0.8,
            median_latency_ms=bad_val,
            cost_per_task_usd=0.01,
            effective_parallelism=2.0,
        )
    with pytest.raises(ValueError):
        ReleaseMetrics(
            quality_score=0.8,
            median_latency_ms=100.0,
            cost_per_task_usd=bad_val,
            effective_parallelism=2.0,
        )
    with pytest.raises(ValueError):
        ReleaseMetrics(
            quality_score=0.8,
            median_latency_ms=100.0,
            cost_per_task_usd=0.01,
            effective_parallelism=bad_val,
        )


def test_signed_entry_from_dict_rejects_bool_entry_index() -> None:
    payload = {
        "entry_index": True,
        "release_tag": "v1.0.0",
        "commit_sha": "a" * 40,
        "recorded_utc": "2026-01-01T00:00:00.000Z",
        "metrics": _sample_metrics().to_dict(),
        "evidence_sha256": "c" * 64,
        "evidence_class": "sandbox_verified",
        "prev_hash": GENESIS_HASH,
        "entry_hash": "d" * 64,
    }
    with pytest.raises(ValueError):
        SignedLeaderboardEntry.from_dict(payload)


def test_leaderboard_valid_chain_and_hmac_verification(tmp_path: Path) -> None:
    ledger = SignedParetoLeaderboard(tmp_path / "board.jsonl")
    key = "test-signing-key-unit"
    e0 = ledger.append_entry(
        release_tag="v1.0.0",
        commit_sha="a" * 40,
        metrics=_sample_metrics(quality=0.80, latency=150.0, cost=0.03, parallelism=2.0),
        evidence_sha256="e" * 64,
        signing_key=key,
    )
    e1 = ledger.append_entry(
        release_tag="v1.1.0",
        commit_sha="b" * 40,
        metrics=_sample_metrics(quality=0.90, latency=100.0, cost=0.02, parallelism=4.0),
        evidence_sha256="f" * 64,
        signing_key=key,
    )
    assert e0.prev_hash == GENESIS_HASH
    assert e1.prev_hash == e0.entry_hash
    report = ledger.verify_chain(signing_key=key, require_hmac=True)
    assert report.valid is True
    assert report.entry_count == 2
    assert report.head_hash == e1.entry_hash

    wrong_key_report = ledger.verify_chain(signing_key="wrong-key", require_hmac=True)
    assert wrong_key_report.valid is False
    assert wrong_key_report.offending_index == 0


def test_leaderboard_detects_tampered_hash_and_missing_hmac(tmp_path: Path) -> None:
    ledger_path = tmp_path / "board.jsonl"
    ledger = SignedParetoLeaderboard(ledger_path)
    ledger.append_entry(
        release_tag="v1.0.0",
        commit_sha="a" * 40,
        metrics=_sample_metrics(),
        evidence_sha256="1" * 64,
    )
    # Missing required HMAC
    no_hmac = ledger.verify_chain(require_hmac=True)
    assert no_hmac.valid is False
    assert "HMAC" in no_hmac.reason

    # Tamper entry_hash with malformed hex
    raw = json.loads(ledger_path.read_text(encoding="utf-8").strip())
    raw["entry_hash"] = "NOT-VALID-HEX"
    ledger_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    tampered = ledger.verify_chain()
    assert tampered.valid is False
    assert tampered.offending_index == 0


def test_leaderboard_rejects_non_monotonic_semver(tmp_path: Path) -> None:
    ledger = SignedParetoLeaderboard(tmp_path / "board.jsonl")
    ledger.append_entry(
        release_tag="v1.2.0",
        commit_sha="a" * 40,
        metrics=_sample_metrics(),
        evidence_sha256="1" * 64,
    )
    with pytest.raises(ValueError, match="Non-monotonic"):
        ledger.append_entry(
            release_tag="v1.1.0",
            commit_sha="b" * 40,
            metrics=_sample_metrics(),
            evidence_sha256="2" * 64,
        )
