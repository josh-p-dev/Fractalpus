"""Behavioral tests for memory-cone scar eviction policy (XU-2 #7492)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from itertools import pairwise

from fractalpus.memory.cone_compactor import CompactionReceipt, compact_memory_cone
from fractalpus.memory.scar_eviction_policy import (
    apply_scar_eviction_policy,
    evaluate_scar_eviction,
    is_safety_rail_entry,
)


def test_safety_rails_never_evicted_even_when_ancient_and_zero_hits() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    ancient = (now - timedelta(days=365)).isoformat()
    entry = {
        "kind": "scar",
        "record_id": "p0-secret-wall",
        "summary": "P0 guardrail: never leak credentials or private keys",
        "severity": "p0",
        "hit_count": 0,
        "updated_at_utc": ancient,
    }
    assert is_safety_rail_entry(entry) is True
    decision = evaluate_scar_eviction(
        entry,
        now_utc=now,
        half_life_hours=24.0,
        stale_after_hours=48.0,
        min_retention_score=0.5,
        zero_hit_stale_penalty=10.0,
    )
    assert decision.action == "keep"
    assert decision.safety_rail is True
    assert "safety_rail_protected" in decision.reason_codes


def test_high_roi_scar_outlasts_stale_zero_hit_low_severity_scar() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=30)).isoformat()
    high_roi = {
        "kind": "scar",
        "record_id": "scar-high-roi",
        "summary": "Prevent deadlocks during parallel merge closeout",
        "severity": "medium",
        "hit_count": 40,
        "tokens_saved": 12000,
        "errors_prevented": 6,
        "updated_at_utc": old_ts,
    }
    low_roi = {
        "kind": "scar",
        "record_id": "scar-stale-noise",
        "summary": "Minor formatting reminder from old sprint",
        "severity": "low",
        "hit_count": 0,
        "tokens_saved": 0,
        "errors_prevented": 0,
        "updated_at_utc": old_ts,
    }
    report = apply_scar_eviction_policy(
        [high_roi, low_roi],
        now_utc=now,
        half_life_hours=168.0,
        stale_after_hours=168.0,
        min_retention_score=0.0,
        zero_hit_stale_penalty=0.75,
    )
    assert report.input_count == 2
    assert report.kept_count == 1
    assert report.evicted_count == 1
    assert report.kept_entries[0]["record_id"] == "scar-high-roi"
    assert report.evicted_entries[0]["record_id"] == "scar-stale-noise"


def test_staleness_decay_monotonically_lowers_retention_score() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    ages_days = [0, 2, 7, 21, 60]
    scores: list[float] = []
    for days in ages_days:
        entry = {
            "kind": "scar",
            "record_id": f"scar-age-{days}",
            "summary": "Recurring build hint",
            "severity": "medium",
            "hit_count": 3,
            "updated_at_utc": (now - timedelta(days=days)).isoformat(),
        }
        decision = evaluate_scar_eviction(entry, now_utc=now, half_life_hours=168.0)
        scores.append(decision.retention_score)

    for earlier, later in pairwise(scores):
        assert earlier > later


def test_compact_memory_cone_integration_and_receipt_accounting() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    stale_ts = (now - timedelta(days=45)).isoformat()
    fresh_ts = (now - timedelta(hours=2)).isoformat()
    entries = [
        {
            "kind": "scar",
            "record_id": "p0-rail",
            "summary": "Critical guardrail: fail closed on invalid JSON",
            "severity": "critical",
            "hit_count": 0,
            "updated_at_utc": stale_ts,
        },
        {
            "kind": "scar",
            "record_id": "stale-low-roi",
            "summary": "Old low-value note",
            "severity": "low",
            "hit_count": 0,
            "updated_at_utc": stale_ts,
        },
        {
            "kind": "scar",
            "record_id": "fresh-active",
            "summary": "Active hint for current wave",
            "severity": "medium",
            "hit_count": 2,
            "updated_at_utc": fresh_ts,
        },
    ]

    result = compact_memory_cone(entries, now_utc=now, eviction_policy=True)
    receipt = result.receipt
    assert isinstance(receipt, CompactionReceipt)
    assert receipt.input_entries == 3
    assert receipt.evicted_low_roi == 1
    assert receipt.output_entries == 2
    assert receipt.critical_retained == 1
    assert receipt.to_dict()["evicted_low_roi"] == 1
    kept_ids = {entry["record_id"] for entry in result.entries}
    assert kept_ids == {"p0-rail", "fresh-active"}

    # Backward-compatible default keeps eviction_policy disabled.
    default_res = compact_memory_cone(entries, now_utc=now)
    assert default_res.receipt.evicted_low_roi == 0
    assert default_res.receipt.output_entries == 3


def test_missing_timestamp_and_malformed_numeric_fields_fail_safely() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    no_ts_entry = {
        "kind": "scar",
        "record_id": "scar-no-ts",
        "summary": "Entry without timestamp",
        "severity": "low",
    }
    bad_num_entry = {
        "kind": "scar",
        "record_id": "scar-bad-num",
        "summary": "Entry with malformed counters",
        "severity": "low",
        "hit_count": "not-a-number",
        "updated_at_utc": (now - timedelta(days=90)).isoformat(),
    }

    d1 = evaluate_scar_eviction(no_ts_entry, now_utc=now)
    assert d1.action == "keep"
    assert d1.age_hours is None
    assert "missing_timestamp" in d1.reason_codes

    d2 = evaluate_scar_eviction(bad_num_entry, now_utc=now)
    assert d2.action == "keep"
    assert "malformed_numeric_field" in d2.reason_codes
