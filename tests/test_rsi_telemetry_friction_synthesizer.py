"""Behavioral tests for RSI telemetry miner determinism and friction gate hardening."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.rsi.friction_gate_synthesizer import (
    PreMergeGateSpec,
    load_gate_specs,
    prune_gates,
    run_gate_checks,
    synthesize_pre_merge_gates,
)
from fractalpus.rsi.telemetry_miner import (
    FrictionBottleneck,
    MASTTag,
    SanitizedTraceRecord,
    TelemetryMiner,
    _safe_bool_or_int,
    _safe_float,
    _safe_int,
)


def _sample_record(**overrides: object) -> SanitizedTraceRecord:
    base: dict[str, object] = {
        "trace_id": "t-1",
        "wave": "w-1",
        "level": "L3",
        "role": "builder",
        "model_tier": "low",
        "steps": 10,
        "ops_steps": 2,
        "strategy_steps": 8,
        "compactions": 0,
        "ci_passed": 1,
        "ci_failed": 0,
        "duration_s": 12.5,
        "status": "completed",
        "pr_merged": True,
        "mast_tags": (MASTTag.NONE,),
        "stall_seconds": 0.0,
        "retry_count": 0,
        "gear": "default",
        "budget_utilization": 0.25,
    }
    base.update(overrides)
    return SanitizedTraceRecord(**base)  # type: ignore[arg-type]


def _sample_gate(**overrides: object) -> PreMergeGateSpec:
    base: dict[str, object] = {
        "gate_id": "gate-a",
        "family": "test_family",
        "reason": "test",
        "created_at_utc": "2026-01-01T00:00:00Z",
        "expires_at_utc": "2026-02-01T00:00:00Z",
        "expires_after_waves": 5,
        "created_wave": 1,
        "status": "active",
        "superseded_by": None,
        "evidence_count": 2,
        "mast_tags": ("ci_failure",),
        "target_globs": ("*.py",),
        "check_kind": "pattern_forbidden",
        "check_config": {"pattern": "BAD_TOKEN"},
    }
    base.update(overrides)
    return PreMergeGateSpec(**base)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_value",
    [float("nan"), float("inf"), float("-inf"), "nan", "NaN", "inf", "-inf"],
)
def test_safe_float_rejects_non_finite_values(bad_value: object) -> None:
    result = _safe_float(bad_value, default=1.5)
    assert math.isfinite(result)
    assert result == 1.5


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_safe_int_and_bool_or_int_reject_non_finite_floats(bad_value: float) -> None:
    assert _safe_int(bad_value, default=7) == 7
    assert _safe_bool_or_int(bad_value, default=3) == 3


def test_safe_float_sanitizes_non_finite_default() -> None:
    assert _safe_float("not-a-number", default=float("nan")) == 0.0
    assert _safe_float(float("inf"), default=float("-inf")) == 0.0


@pytest.mark.parametrize("field_name", ["duration_s", "stall_seconds", "budget_utilization"])
@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_trace_record_rejects_non_finite_fields(field_name: str, bad_value: float) -> None:
    with pytest.raises(ValueError, match=field_name):
        _sample_record(**{field_name: bad_value})


@pytest.mark.parametrize("field_name", ["total_cost_impact", "mean_severity"])
@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_bottleneck_rejects_non_finite_fields(field_name: str, bad_value: float) -> None:
    with pytest.raises(ValueError, match=field_name):
        FrictionBottleneck(
            mast_tag=MASTTag.CI_FAILURE,
            occurrence_count=1,
            total_cost_impact=bad_value if field_name == "total_cost_impact" else 1.0,
            mean_severity=bad_value if field_name == "mean_severity" else 0.5,
            sample_trace_ids=("t-1",),
            attribution_summary="summary",
        )


def test_trace_record_from_dict_fails_closed() -> None:
    with pytest.raises(TypeError, match="mapping"):
        SanitizedTraceRecord.from_dict(["not", "a", "dict"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="trace_id"):
        SanitizedTraceRecord.from_dict({"trace_id": "   "})
    with pytest.raises(TypeError, match="mast_tags"):
        SanitizedTraceRecord.from_dict({"trace_id": "t-1", "mast_tags": "ci_failure"})


def test_mine_run_dirs_is_deterministic_and_records_corrupt_json(tmp_path: Path) -> None:
    dir_a = tmp_path / "alpha" / "run"
    dir_b = tmp_path / "beta" / "run"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)

    (dir_a / "DONE.json").write_text(
        json.dumps({"conversation_id": "c-alpha", "steps": 5, "duration_s": float("inf")}),
        encoding="utf-8",
    )
    (dir_b / "DONE.json").write_text("{corrupt json", encoding="utf-8")

    miner = TelemetryMiner()
    bundle_1 = miner.mine_run_dirs([dir_b, dir_a])
    bundle_2 = miner.mine_run_dirs([dir_a, dir_b])

    assert bundle_1.bundle_id == bundle_2.bundle_id
    assert [r.trace_id for r in bundle_1.records] == [r.trace_id for r in bundle_2.records]
    assert bundle_1.parse_errors == 1
    assert all(math.isfinite(r.duration_s) for r in bundle_1.records)


def test_gate_spec_from_dict_fails_closed() -> None:
    with pytest.raises(TypeError, match="mapping"):
        PreMergeGateSpec.from_dict("bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="gate_id"):
        PreMergeGateSpec.from_dict({"gate_id": "", "family": "fam"})
    with pytest.raises(ValueError, match="family"):
        PreMergeGateSpec.from_dict({"gate_id": "g-1", "family": "  "})
    with pytest.raises(ValueError, match="check_config"):
        PreMergeGateSpec.from_dict({"gate_id": "g-1", "family": "fam", "check_config": []})


def test_load_gate_specs_fails_closed_on_invalid_schema(tmp_path: Path) -> None:
    missing_key = tmp_path / "missing.json"
    missing_key.write_text(json.dumps({"other": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing 'gates'"):
        load_gate_specs(missing_key)

    bad_type = tmp_path / "bad_type.json"
    bad_type.write_text(json.dumps({"gates": "oops"}), encoding="utf-8")
    with pytest.raises(TypeError, match="expected list"):
        load_gate_specs(bad_type)

    bad_item = tmp_path / "bad_item.json"
    bad_item.write_text(json.dumps({"gates": [123]}), encoding="utf-8")
    with pytest.raises(TypeError, match="must be an object"):
        load_gate_specs(bad_item)


def test_run_gate_checks_fails_closed_on_empty_and_invalid_regex(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text("x = 1\n", encoding="utf-8")

    empty_gate = _sample_gate(gate_id="gate-empty", check_config={"pattern": "   "})
    regex_gate = _sample_gate(
        gate_id="gate-regex",
        check_config={"pattern": "[unclosed", "regex": True},
    )

    report = run_gate_checks([regex_gate, empty_gate], tmp_path)
    assert report.passed is False
    assert report.failed_gates == 2
    assert [r.gate_id for r in report.results] == ["gate-empty", "gate-regex"]
    assert "empty pattern" in report.results[0].violations[0].message.lower()
    assert "invalid gate regex" in report.results[1].violations[0].message.lower()


@pytest.mark.parametrize("bad_age", [float("nan"), float("inf"), float("-inf"), -1.0])
def test_run_gate_checks_rejects_invalid_stale_lock_age(tmp_path: Path, bad_age: float) -> None:
    with pytest.raises(ValueError, match="stale_lock_age_seconds"):
        run_gate_checks([_sample_gate()], tmp_path, stale_lock_age_seconds=bad_age)


def test_synthesize_pre_merge_gates_rejects_invalid_thresholds(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="min_occurrences"):
        synthesize_pre_merge_gates([tmp_path], min_occurrences=0)
    with pytest.raises(ValueError, match="expiry_days"):
        synthesize_pre_merge_gates([tmp_path], expiry_days=-1)
    with pytest.raises(ValueError, match="expiry_waves"):
        synthesize_pre_merge_gates([tmp_path], expiry_waves=-1)


def test_prune_gates_returns_deterministically_sorted_results() -> None:
    g_z = _sample_gate(gate_id="gate-z", family="fam-z", created_at_utc="2026-01-01T00:00:00Z")
    g_a = _sample_gate(gate_id="gate-a", family="fam-a", created_at_utc="2026-01-01T00:00:00Z")
    g_old = _sample_gate(
        gate_id="gate-m",
        family="fam-m",
        created_at_utc="2025-01-01T00:00:00Z",
        expires_at_utc="2025-02-01T00:00:00Z",
    )

    report = prune_gates([g_z, g_old, g_a], now_utc="2026-01-10T00:00:00Z", current_wave=1)
    assert [g.gate_id for g in report.active] == ["gate-a", "gate-z"]
    assert [g.gate_id for g in report.pruned] == ["gate-m"]
