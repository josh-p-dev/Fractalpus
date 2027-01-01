"""Behavioral tests for multi_seat_crucible (XL-1, #7438)."""

from __future__ import annotations

import json
import math

import pytest

from fractalpus.arena_v2.multi_seat_crucible import (
    IsolationDimension,
    ProvenanceMode,
    SeatEvent,
    SeatSample,
    compute_jains_index,
    main,
    run_crucible,
)


def _clean_seat(seat_id: str, completions: int = 5, latency_ms: float = 12.0) -> SeatSample:
    return SeatSample(
        seat_id=seat_id,
        completions=completions,
        latencies_ms=tuple(latency_ms for _ in range(completions)),
        events=tuple(
            SeatEvent(dimension=dim, source_seat=seat_id, observed_seat=seat_id, latency_ms=latency_ms)
            for dim in IsolationDimension
        ),
    )


def test_clean_isolation_across_n_seats() -> None:
    samples = [_clean_seat(f"seat-{i}") for i in range(1, 13)]
    res = run_crucible(samples, mode=ProvenanceMode.SYNTHETIC_TEST)

    assert res.status == "pass"
    assert res.seat_count == 12
    assert res.isolation is not None
    assert res.isolation.all_clean is True
    assert res.isolation.focus_clean is True
    assert res.isolation.input_clean is True
    assert res.isolation.audio_clean is True
    assert res.isolation.bleeds == ()
    assert res.fairness is not None
    assert math.isclose(res.fairness.jains_index, 1.0, rel_tol=1e-9)
    assert res.fairness.starved_seats == ()


@pytest.mark.parametrize(
    ("dim", "expected_attr"),
    [
        (IsolationDimension.FOCUS, "focus_clean"),
        (IsolationDimension.INPUT, "input_clean"),
        (IsolationDimension.AUDIO, "audio_clean"),
    ],
)
def test_injected_cross_seat_bleed_detected(dim: IsolationDimension, expected_attr: str) -> None:
    bleed_event = SeatEvent(
        dimension=dim,
        source_seat="seat-1",
        observed_seat="seat-2",
        latency_ms=5.0,
        detail=f"injected {dim.value} bleed",
    )
    samples = [
        SeatSample(
            seat_id="seat-1",
            completions=4,
            latencies_ms=(10.0, 10.0, 10.0, 10.0),
            events=(bleed_event,),
        ),
        _clean_seat("seat-2", completions=4, latency_ms=10.0),
    ]

    res = run_crucible(samples, mode=ProvenanceMode.SYNTHETIC_TEST)

    assert res.status == "fail"
    assert res.isolation is not None
    assert res.isolation.all_clean is False
    assert getattr(res.isolation, expected_attr) is False
    assert len(res.isolation.bleeds) == 1
    assert res.isolation.bleeds[0].dimension == dim.value
    assert res.isolation.bleeds[0].source_seat == "seat-1"
    assert res.isolation.bleeds[0].observed_seat == "seat-2"


def test_fairness_skew_and_starvation_detection() -> None:
    samples = [
        _clean_seat("seat-1", completions=20, latency_ms=5.0),
        _clean_seat("seat-2", completions=2, latency_ms=50.0),
        _clean_seat("seat-3", completions=0, latency_ms=100.0),
    ]

    res = run_crucible(samples, mode=ProvenanceMode.SYNTHETIC_TEST)

    assert res.status == "fail"
    assert res.fairness is not None
    assert res.fairness.jains_index < 0.6
    assert math.isclose(res.fairness.min_latency_ms, 5.0)
    assert math.isclose(res.fairness.max_latency_ms, 50.0)
    assert math.isclose(res.fairness.latency_skew_delta_ms, 45.0)
    assert math.isclose(res.fairness.latency_skew_ratio, 10.0)
    assert math.isclose(res.fairness.throughput_share["seat-1"], 20 / 22)
    assert math.isclose(res.fairness.throughput_share["seat-2"], 2 / 22)
    assert math.isclose(res.fairness.throughput_share["seat-3"], 0.0)
    assert "seat-2" in res.fairness.starved_seats
    assert "seat-3" in res.fairness.starved_seats
    assert "seat-1" not in res.fairness.starved_seats


def test_jains_index_edge_cases() -> None:
    assert compute_jains_index([]) == 1.0
    assert compute_jains_index([0.0, 0.0]) == 1.0
    assert math.isclose(compute_jains_index([10.0, 10.0, 10.0]), 1.0)
    assert math.isclose(compute_jains_index([10.0, 0.0]), 0.5)


def test_provenance_honesty_and_stage_b_paused_guard() -> None:
    syn = run_crucible(seat_count=3, mode=ProvenanceMode.SYNTHETIC_TEST)
    assert syn.provenance == "synthetic_test"
    assert syn.status == "pass"
    assert any("Synthetic" in w for w in syn.warnings)

    dry = run_crucible(seat_count=3, mode=ProvenanceMode.DRY_RUN)
    assert dry.provenance == "dry_run"
    assert dry.status == "pass"
    assert any("Dry-run" in w for w in dry.warnings)

    live_paused = run_crucible(seat_count=3, mode=ProvenanceMode.LIVE_EXECUTION, stage_b_paused=True)
    assert live_paused.provenance == "live_execution"
    assert live_paused.stage_b_paused is True
    assert live_paused.status == "skipped_stage_b_paused"
    assert live_paused.isolation is None
    assert live_paused.fairness is None
    assert "5610" in live_paused.reason


def test_cli_json_output_and_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    rc_ok = main(["--seats", "6", "--mode", "synthetic_test", "--json"])
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["status"] == "pass"
    assert payload_ok["provenance"] == "synthetic_test"
    assert payload_ok["seat_count"] == 6
    assert payload_ok["isolation"]["all_clean"] is True
    assert payload_ok["canon_law_1_mode"] == "hybrid_read_hardware_write"

    rc_skip = main(["--seats", "4", "--mode", "live_execution", "--stage-b-paused", "--json"])
    assert rc_skip == 2
    payload_skip = json.loads(capsys.readouterr().out)
    assert payload_skip["status"] == "skipped_stage_b_paused"
    assert payload_skip["stage_b_paused"] is True


def test_cross_family_pareto_arena_wiring() -> None:
    from fractalpus.arena_v2.cross_family_pareto_arena import (
        CrossFamilyParetoArena,
        FixedBudgetSpec,
    )

    budget = FixedBudgetSpec(budget_id="xl1-wiring-budget", task_ids=("t1",), max_tasks=1)
    arena = CrossFamilyParetoArena(budget)
    receipt = arena.evaluate_multi_seat_crucible(seat_count=4, mode="synthetic_test", stage_b_paused=True)
    assert receipt["status"] == "pass"
    assert receipt["provenance"] == "synthetic_test"
    assert receipt["seat_count"] == 4
    assert receipt["isolation"]["all_clean"] is True
