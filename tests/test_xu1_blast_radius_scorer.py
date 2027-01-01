"""Behavioral tests for Reopen Radar blast_radius_scorer (XU-1 / #7491)."""

from __future__ import annotations

import itertools
from pathlib import Path

from fractalpus.reopen_radar.blast_radius_scorer import (
    BlastRadiusInput,
    BlastRadiusScore,
    rank_unlock_receipts,
    score_blast_radius,
)
from fractalpus.reopen_radar.models import TriggerCondition
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.trigger_evaluator import (
    TriggerEvaluator,
    evaluate_wave_telemetry,
)


def test_p0_critical_high_recurrence_outranks_p3_low_leaf() -> None:
    p0 = BlastRadiusInput(
        identifier="rcpt-p0",
        hypothesis_id="hyp-sec",
        recurrence_count=8,
        subsystems=("security", "autopilot"),
        modules=("hooks",),
        severity="P0",
        age_seconds=60.0,
        has_regression_test=False,
        safety_rail_touched=True,
    )
    p3 = BlastRadiusInput(
        identifier="rcpt-p3",
        hypothesis_id="hyp-leaf",
        recurrence_count=1,
        subsystems=("docs",),
        modules=("readme",),
        severity="P3",
        age_seconds=60.0,
        has_regression_test=True,
        safety_rail_touched=False,
    )

    ranked = rank_unlock_receipts([p3, p0])
    assert len(ranked) == 2
    assert ranked[0].identifier == "rcpt-p0"
    assert ranked[1].identifier == "rcpt-p3"
    assert ranked[0].score > ranked[1].score
    assert ranked[0].priority_band == "critical"
    assert ranked[0].should_block_merge is True
    assert ranked[1].priority_band == "low"
    assert ranked[1].should_block_merge is False


def test_recency_decay_reduces_score_for_stale_signals() -> None:
    fresh = score_blast_radius(
        BlastRadiusInput(
            identifier="fresh",
            severity="P1",
            recurrence_count=4,
            subsystems=("bus",),
            age_seconds=60.0,
        )
    )
    stale = score_blast_radius(
        BlastRadiusInput(
            identifier="stale",
            severity="P1",
            recurrence_count=4,
            subsystems=("bus",),
            age_seconds=30.0 * 86400.0,
        )
    )
    assert fresh.score > stale.score
    assert stale.components["recency_multiplier"] < fresh.components["recency_multiplier"]
    assert "stale_signal_decayed" in stale.reason_codes


def test_monotonicity_and_bounds() -> None:
    scores: list[float] = []
    for count in (0, 1, 2, 5, 10, 50, 500):
        res = score_blast_radius(
            BlastRadiusInput(
                identifier=f"c-{count}",
                severity="P1",
                recurrence_count=count,
                subsystems=("core",),
                age_seconds=0.0,
            )
        )
        assert isinstance(res, BlastRadiusScore)
        assert 0.0 <= res.score <= 100.0
        scores.append(res.score)

    for prev, curr in itertools.pairwise(scores):
        assert curr >= prev


def test_malformed_and_missing_fields_fail_safely() -> None:
    result_empty = score_blast_radius({})
    assert 0.0 <= result_empty.score <= 100.0
    assert "severity_defaulted" in result_empty.reason_codes
    assert "recency_unknown" in result_empty.reason_codes

    result_weird = score_blast_radius(
        {
            "identifier": "weird",
            "recurrence_count": "not-a-number",
            "age_seconds": "bad-age",
            "timestamp_utc": "not-a-timestamp",
            "severity": 12345,
            "has_regression_test": "maybe",
            "safety_rail_touched": None,
        },
        now_utc="2026-12-31T00:00:00Z",
    )
    assert 0.0 <= result_weird.score <= 100.0
    assert result_weird.identifier == "weird"
    assert result_weird.to_dict()["priority_band"] in {"critical", "high", "medium", "low"}

    result_none = score_blast_radius(None)
    assert 0.0 <= result_none.score <= 100.0


def test_trigger_evaluator_emits_ranked_blast_radius_scores(tmp_path: Path) -> None:
    store = tmp_path / ".ops" / "reopen_radar.jsonl"
    reg = ReopenRadarRegistry(store_path=store, repo_root=tmp_path)
    reg.register(
        hypothesis_id="hyp-xu1",
        title="Hook latency drops below threshold",
        conditions=(TriggerCondition("blood_hook_latency_ms", "<=", 10.0, unit="ms"),),
        proposed_wave_action="Promote fast hook",
    )

    evaluator = TriggerEvaluator(tmp_path, store_path=store)
    result = evaluator.evaluate(
        wave_telemetry={
            "blood_hook": {"latency_ms": 2.5},
            "telemetry_timestamp_utc": "2026-12-31T12:00:00Z",
        },
        wave_id="wave-xu1",
        now_utc="2026-12-31T12:05:00Z",
    )

    assert result.reopened_count == 1
    assert len(result.blast_radius_scores) == 1
    entry = result.blast_radius_scores[0]
    assert entry["hypothesis_id"] == "hyp-xu1"
    assert 0.0 <= entry["score"] <= 100.0
    assert result.to_dict()["blast_radius_scores"] == list(result.blast_radius_scores)

    # Also verify callable helper returns the same schema on an empty store.
    dry_result = evaluate_wave_telemetry(tmp_path, store_path=store, dry_run=True)
    assert isinstance(dry_result.blast_radius_scores, tuple)
