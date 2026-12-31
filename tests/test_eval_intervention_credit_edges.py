"""Behavioral edge-case tests for fail-closed SS-31 intervention telemetry and credit."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.eval.intervention_telemetry import (
    InterventionRecord,
    compute_intervention_metrics,
    evaluate_intervention_record,
    query_interventions,
    record_intervention,
    record_plan_delta_intervention,
    update_memory_credit_from_records,
)
from fractalpus.eval.memory_intervention_credit import MemoryInterventionCreditUpdater
from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
)


def test_memory_credit_rejects_non_finite_and_invalid_constructor_args() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), True, False, "0.5"):
        with pytest.raises((TypeError, ValueError)):
            MemoryInterventionCreditUpdater(initial_trust=bad)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            MemoryInterventionCreditUpdater(prevented_boost=bad)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            MemoryInterventionCreditUpdater(validated_hazard_boost=bad)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            MemoryInterventionCreditUpdater(cry_wolf_penalty=bad)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            MemoryInterventionCreditUpdater(partial_mitigation_delta=bad)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        MemoryInterventionCreditUpdater(prevented_boost=-0.01)
    with pytest.raises(ValueError):
        MemoryInterventionCreditUpdater(validated_hazard_boost=-0.01)
    with pytest.raises(ValueError):
        MemoryInterventionCreditUpdater(cry_wolf_penalty=-0.01)


def test_memory_credit_rejects_malformed_source_and_receipt() -> None:
    updater = MemoryInterventionCreditUpdater()
    with pytest.raises(ValueError):
        updater.get_state("")
    with pytest.raises(ValueError):
        updater.get_state("   ")
    with pytest.raises(TypeError):
        updater.update("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        updater.update({"classification": NO_WARNING}, source_id="  ")
    with pytest.raises(ValueError):
        updater.update({"classification": "UNKNOWN_CLASS", "source": "scar"})
    with pytest.raises(ValueError):
        updater.update({"classification": None, "source": "scar"})


def test_memory_credit_rejects_non_finite_or_out_of_bounds_risk() -> None:
    updater = MemoryInterventionCreditUpdater()
    for bad in (float("nan"), float("inf"), float("-inf"), -0.1, 1.1, True):
        with pytest.raises((TypeError, ValueError)):
            updater.update(
                {"classification": HEEDED_AND_PREVENTED, "source": "scar", "predicted_risk": bad}
            )
        with pytest.raises((TypeError, ValueError)):
            updater.update(
                {"classification": HEEDED_AND_PREVENTED, "source": "scar", "predicted_risk": 0.8},
                baseline_failure_risk=bad,  # type: ignore[arg-type]
            )


def test_memory_credit_valid_round_trip_and_cassandra_cure() -> None:
    updater = MemoryInterventionCreditUpdater(initial_trust=0.50)
    r1 = updater.update(
        {
            "warning_id": "w-1",
            "source": "memory_cone",
            "classification": HEEDED_AND_PREVENTED,
            "predicted_risk": 0.9,
        },
        baseline_failure_risk=0.75,
    )
    assert r1.cassandra_paradox_cured is True
    assert r1.new_trust_weight > r1.previous_trust_weight
    assert r1.new_naive_weight < r1.previous_naive_weight
    assert math.isfinite(r1.regret_lower_bound)
    assert math.isfinite(r1.regret_upper_bound)

    r2 = updater.update(
        {
            "warning_id": "w-2",
            "source": "memory_cone",
            "classification": IGNORED_SUCCEEDED,
            "predicted_risk": 0.8,
        }
    )
    assert r2.new_trust_weight < r2.previous_trust_weight


def test_telemetry_rejects_non_finite_risk_and_bad_context(tmp_path: Path) -> None:
    ledger = tmp_path / "interventions.jsonl"
    for bad in (float("nan"), float("inf"), float("-inf"), True, "bad"):
        with pytest.raises((TypeError, ValueError)):
            evaluate_intervention_record(
                warning_issued=True,
                plan_delta_detected=True,
                outcome="success",
                predicted_risk=bad,  # type: ignore[arg-type]
            )
        with pytest.raises((TypeError, ValueError)):
            record_intervention(
                warning_id="w-bad",
                warning_source="scar",
                warning_issued=True,
                plan_delta_detected=True,
                outcome="success",
                lane_cid="lane-1",
                predicted_risk=bad,  # type: ignore[arg-type]
                ledger_path=ledger,
            )

    with pytest.raises(TypeError):
        InterventionRecord.from_mapping("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        InterventionRecord.from_mapping({"context": ["bad"]})
    with pytest.raises(TypeError):
        record_intervention(
            warning_id="w-ctx",
            warning_source="scar",
            warning_issued=True,
            plan_delta_detected=False,
            outcome="success",
            lane_cid="lane-1",
            context="not-a-mapping",  # type: ignore[arg-type]
            ledger_path=ledger,
        )
    with pytest.raises(ValueError):
        record_plan_delta_intervention(
            warning_id="w-delta",
            warning_source="scar",
            pre_plan={"steps": ["a"]},
            post_plan={"steps": ["b"]},
            outcome="success",
            lane_cid="lane-1",
            delta_threshold=float("nan"),
            ledger_path=ledger,
        )


def test_telemetry_fails_closed_on_malformed_jsonl(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad_json.jsonl"
    bad_json.write_text("{not-valid-json\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed intervention telemetry line 1"):
        query_interventions(ledger_path=bad_json)

    non_mapping = tmp_path / "non_mapping.jsonl"
    non_mapping.write_text(json.dumps([1, 2, 3]) + "\n", encoding="utf-8")
    with pytest.raises(TypeError, match="Malformed intervention telemetry line 1"):
        query_interventions(ledger_path=non_mapping)


def test_telemetry_valid_round_trip_and_credit_validation(tmp_path: Path) -> None:
    ledger = tmp_path / "ok.jsonl"
    rec = record_intervention(
        warning_id="w-ok",
        warning_source="scar",
        warning_issued=True,
        plan_delta_detected=True,
        outcome="success",
        lane_cid="lane-1",
        predicted_risk=0.85,
        context={"step": "reroute"},
        ledger_path=ledger,
    )
    loaded = query_interventions(ledger_path=ledger)
    assert len(loaded) == 1
    assert loaded[0].warning_id == rec.warning_id

    metrics = compute_intervention_metrics(ledger_path=ledger)
    assert metrics.total_records == 1
    assert metrics.prevented_disasters == 1

    with pytest.raises(TypeError):
        update_memory_credit_from_records(["not-a-record"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        update_memory_credit_from_records(loaded, baseline_failure_risk=float("nan"))
    with pytest.raises(ValueError):
        update_memory_credit_from_records(loaded, baseline_failure_risk=1.5)
