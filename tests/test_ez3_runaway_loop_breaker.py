"""Behavioral and adversarial tests for EZ-3 #8885 runaway-loop circuit breaker."""

from __future__ import annotations

import math

import pytest

from fractalpus.budget.ledger import (
    evaluate_runaway_loop_breaker as ledger_evaluate_runaway_loop_breaker,
)
from fractalpus.budget.runaway_loop_breaker import (
    ShiftSpendEvent,
    evaluate_runaway_loop_breaker,
)


def _ev(
    event_id: str,
    sig: str,
    cost: float,
    progress: float = 0.0,
    succeeded: bool = False,
    ts: float = 100.0,
) -> ShiftSpendEvent:
    return ShiftSpendEvent(
        event_id=event_id,
        action_signature=sig,
        cost_usd=cost,
        progress_delta=progress,
        succeeded=succeeded,
        timestamp=ts,
    )


def test_empty_events_stays_open() -> None:
    decision = evaluate_runaway_loop_breaker([])
    assert decision.tripped is False
    assert decision.reason == "no_events"
    assert decision.triggering_signature is None
    assert decision.repeat_streak == 0
    assert decision.zero_progress_spend_usd == 0.0
    assert decision.evaluated_events == 0


def test_repeated_unproductive_signature_trips_breaker() -> None:
    events = [
        _ev("e1", "retry_tool_x", 0.10, progress=0.0, succeeded=False, ts=1.0),
        _ev("e2", "retry_tool_x", 0.10, progress=0.0, succeeded=False, ts=2.0),
        _ev("e3", "retry_tool_x", 0.10, progress=0.0, succeeded=False, ts=3.0),
    ]
    decision = evaluate_runaway_loop_breaker(events, repeat_streak_threshold=3)
    assert decision.tripped is True
    assert decision.triggering_signature == "retry_tool_x"
    assert decision.repeat_streak == 3
    assert math.isclose(decision.zero_progress_spend_usd, 0.30, rel_tol=1e-9)
    assert math.isclose(decision.spend_velocity_ratio, 1.0, rel_tol=1e-9)
    assert decision.evaluated_events == 3


def test_distinct_productive_events_stay_open() -> None:
    events = [
        _ev("e1", "step_a", 0.50, progress=1.0, succeeded=True, ts=1.0),
        _ev("e2", "step_b", 0.50, progress=1.0, succeeded=True, ts=2.0),
        _ev("e3", "step_c", 0.50, progress=1.0, succeeded=True, ts=3.0),
        _ev("e4", "step_d", 0.50, progress=1.0, succeeded=True, ts=4.0),
    ]
    decision = evaluate_runaway_loop_breaker(events)
    assert decision.tripped is False
    assert decision.triggering_signature is None
    assert decision.repeat_streak == 0
    assert decision.zero_progress_spend_usd == 0.0


def test_spend_spike_velocity_and_z_score_trip_on_unproductive_event() -> None:
    events = [
        _ev("b1", "a", 0.10, progress=1.0, succeeded=True, ts=1.0),
        _ev("b2", "b", 0.12, progress=1.0, succeeded=True, ts=2.0),
        _ev("b3", "c", 0.08, progress=1.0, succeeded=True, ts=3.0),
        _ev("s1", "loop_x", 1.00, progress=0.0, succeeded=False, ts=4.0),
    ]
    decision = evaluate_runaway_loop_breaker(
        events,
        repeat_streak_threshold=3,
        velocity_ratio_threshold=3.0,
        z_score_threshold=3.0,
    )
    assert decision.tripped is True
    assert decision.triggering_signature == "loop_x"
    assert math.isclose(decision.spend_velocity_ratio, 10.0, rel_tol=1e-6)
    assert decision.z_score > 10.0


@pytest.mark.parametrize(
    ("cost", "progress", "ts"),
    [
        (-0.01, 0.0, 1.0),
        (float("nan"), 0.0, 1.0),
        (float("inf"), 0.0, 1.0),
        (0.10, float("nan"), 1.0),
        (0.10, 0.0, float("inf")),
    ],
)
def test_invalid_numeric_inputs_fail_closed(cost: float, progress: float, ts: float) -> None:
    with pytest.raises(ValueError):
        _ev("bad", "sig", cost, progress=progress, ts=ts)


def test_ledger_wired_entrypoint_matches_direct_call() -> None:
    events = [
        _ev("e1", "dup", 0.25, progress=0.0, succeeded=False, ts=1.0),
        _ev("e2", "dup", 0.25, progress=0.0, succeeded=False, ts=2.0),
        _ev("e3", "dup", 0.25, progress=0.0, succeeded=False, ts=3.0),
    ]
    direct = evaluate_runaway_loop_breaker(events, evaluated_at_utc="2027-01-01T00:00:00+00:00")
    wired = ledger_evaluate_runaway_loop_breaker(
        events, evaluated_at_utc="2027-01-01T00:00:00+00:00"
    )
    assert wired == direct
