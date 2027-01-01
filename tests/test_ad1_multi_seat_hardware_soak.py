"""Behavioral tests for AD1-7950 multi-seat hardware soak crucible."""

from __future__ import annotations

import pytest

from fractalpus.crucibles.multi_seat_hardware_soak import (
    HARDWARE_INPUT_KINDS,
    BackpressureSignal,
    HardwareAction,
    SeatResourceSnapshot,
    compute_latency_summary,
    detect_hollowing_signature,
    detect_resource_leaks,
    evaluate_backpressure,
    run_multi_seat_hardware_soak,
)
from fractalpus.crucibles.multi_seat_real_computer_crucible import (
    SeatLease,
    run_multi_seat_hardware_soak_crucible,
)


def _two_seats() -> tuple[SeatLease, SeatLease]:
    return (
        SeatLease(
            seat_id="seat-alpha",
            focus_owner="window-alpha",
            input_lease_owner="input-alpha",
            audio_sink_owner="sink-alpha",
        ),
        SeatLease(
            seat_id="seat-beta",
            focus_owner="window-beta",
            input_lease_owner="input-beta",
            audio_sink_owner="sink-beta",
        ),
    )


def _all_hardware_actions() -> list[HardwareAction]:
    ordered_kinds = [
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "key_type",
    ]
    assert frozenset(ordered_kinds) == HARDWARE_INPUT_KINDS
    seats = _two_seats()
    actions: list[HardwareAction] = []
    for idx, kind in enumerate(ordered_kinds):
        seat = seats[idx % len(seats)]
        actions.append(
            HardwareAction(
                action_id=f"act-{idx + 1}",
                seat_id=seat.seat_id,
                kind=kind,
                target_window=seat.focus_owner,
                payload={"step": idx + 1, "value": f"input-{kind}"},
                observed_focus_owner=seat.focus_owner,
            )
        )
    return actions


def test_genuine_hardware_action_replay_across_multiple_seats() -> None:
    seats = _two_seats()
    actions = _all_hardware_actions()
    executed: list[str] = []

    def executor(action: HardwareAction) -> float:
        executed.append(action.action_id)
        return 12.5

    receipt = run_multi_seat_hardware_soak(
        seats,
        actions,
        action_executor=executor,
        p95_budget_ms=50.0,
    )

    assert receipt.ok is True
    assert receipt.zero_hollowing_verified is True
    assert receipt.seat_count == 2
    assert receipt.action_count == len(actions)
    assert receipt.accepted_count == len(actions)
    assert receipt.deferred_count == 0
    assert receipt.hollowing_rejections == 0
    assert receipt.focus_theft_events == ()
    assert receipt.leak_findings == ()
    assert receipt.backpressure_triggered is False
    assert executed == [action.action_id for action in actions]
    assert receipt.latency.count == len(actions)
    assert receipt.latency.within_budget is True
    assert receipt.to_dict()["ok"] is True


@pytest.mark.parametrize(
    "signature",
    [
        "blender --background",
        "bpy",
        "fluidsynth",
        "reaper -renderproject",
        "Runtime.evaluate",
        "WM_SETTEXT",
        "curl ",
        "urllib",
    ],
)
def test_zero_hollowing_rejects_synthetic_shortcuts(signature: str) -> None:
    seats = _two_seats()
    action = HardwareAction(
        action_id="hollow-1",
        seat_id=seats[0].seat_id,
        kind="key_type",
        target_window=seats[0].focus_owner,
        payload={"note": "attempted shortcut"},
        raw_command=f"exec {signature} --fast",
        observed_focus_owner=seats[0].focus_owner,
    )

    matched = detect_hollowing_signature(action)
    assert matched is not None

    receipt = run_multi_seat_hardware_soak(seats, [action])
    assert receipt.ok is False
    assert receipt.zero_hollowing_verified is False
    assert receipt.hollowing_rejections == 1
    assert receipt.accepted_count == 0
    assert receipt.action_results[0].hollowing_rejected is True
    assert receipt.action_results[0].accepted is False


def test_unsupported_input_kind_rejected() -> None:
    seats = _two_seats()
    action = HardwareAction(
        action_id="bad-kind-1",
        seat_id=seats[0].seat_id,
        kind="cdp_eval",
        target_window=seats[0].focus_owner,
        payload={"expr": "1 + 1"},
        observed_focus_owner=seats[0].focus_owner,
    )

    receipt = run_multi_seat_hardware_soak(seats, [action])
    assert receipt.ok is False
    assert receipt.accepted_count == 0
    assert receipt.deferred_count == 0
    assert receipt.action_results[0].accepted is False
    assert receipt.action_results[0].hollowing_rejected is False
    assert "unsupported_input_kind" in receipt.action_results[0].reason


def test_compute_latency_summary_within_and_over_budget() -> None:
    samples = [10.0, 20.0, 30.0, 40.0, 100.0]

    within = compute_latency_summary(samples, p95_budget_ms=120.0)
    assert within.count == 5
    assert within.mean_ms == pytest.approx(40.0)
    assert within.p50_ms == pytest.approx(30.0)
    assert within.p95_ms >= within.p50_ms
    assert within.p99_ms >= within.p95_ms
    assert within.max_ms == pytest.approx(100.0)
    assert within.within_budget is True

    over = compute_latency_summary(samples, p95_budget_ms=50.0)
    assert over.within_budget is False
    assert over.budget_ms == pytest.approx(50.0)

    empty = compute_latency_summary([], p95_budget_ms=50.0)
    assert empty.count == 0
    assert empty.mean_ms == 0.0
    assert empty.p50_ms == 0.0
    assert empty.p95_ms == 0.0
    assert empty.p99_ms == 0.0
    assert empty.max_ms == 0.0
    assert empty.within_budget is True


def test_detect_resource_leaks_within_and_above_tolerance() -> None:
    before = [
        SeatResourceSnapshot(seat_id="seat-alpha", handle_count=100, child_process_count=2),
        SeatResourceSnapshot(seat_id="seat-beta", handle_count=80, child_process_count=1),
    ]
    after_clean = [
        SeatResourceSnapshot(seat_id="seat-alpha", handle_count=100, child_process_count=2),
        SeatResourceSnapshot(seat_id="seat-beta", handle_count=81, child_process_count=1),
    ]
    clean_findings = detect_resource_leaks(
        before,
        after_clean,
        handle_tolerance=2,
        process_tolerance=0,
    )
    assert all(not f.handle_leak and not f.process_leak for f in clean_findings)

    after_leaky = [
        SeatResourceSnapshot(seat_id="seat-alpha", handle_count=110, child_process_count=2),
        SeatResourceSnapshot(seat_id="seat-beta", handle_count=80, child_process_count=4),
    ]
    leaky_findings = detect_resource_leaks(
        before,
        after_leaky,
        handle_tolerance=0,
        process_tolerance=0,
    )
    by_seat = {f.seat_id: f for f in leaky_findings}
    assert by_seat["seat-alpha"].handle_leak is True
    assert by_seat["seat-alpha"].handle_delta == 10
    assert by_seat["seat-alpha"].process_leak is False
    assert by_seat["seat-beta"].handle_leak is False
    assert by_seat["seat-beta"].process_leak is True
    assert by_seat["seat-beta"].process_delta == 3


def test_focus_theft_detected_when_observed_owner_diverges() -> None:
    seats = _two_seats()
    action = HardwareAction(
        action_id="theft-1",
        seat_id=seats[0].seat_id,
        kind="mouse_click",
        target_window=seats[0].focus_owner,
        payload={"button": "left"},
        observed_focus_owner=seats[1].focus_owner,
    )

    receipt = run_multi_seat_hardware_soak(seats, [action])
    assert receipt.ok is False
    assert len(receipt.focus_theft_events) == 1
    event = receipt.focus_theft_events[0]
    assert event.seat_id == seats[0].seat_id
    assert event.leased_focus_owner == seats[0].focus_owner
    assert event.observed_focus_owner == seats[1].focus_owner
    assert receipt.action_results[0].focus_theft_detected is True


@pytest.mark.parametrize(
    "signal",
    [
        BackpressureSignal(http_status=429),
        BackpressureSignal(retry_after_seconds=2.5),
        BackpressureSignal(ram_load_pct=92.0),
        BackpressureSignal(cpu_load_pct=95.0),
        BackpressureSignal(latency_ms=400.0),
    ],
)
def test_backpressure_defers_actions_cleanly(signal: BackpressureSignal) -> None:
    should_defer, reason = evaluate_backpressure(signal)
    assert should_defer is True
    assert reason

    seats = _two_seats()
    action = HardwareAction(
        action_id="bp-1",
        seat_id=seats[0].seat_id,
        kind="mouse_move",
        target_window=seats[0].focus_owner,
        payload={"x": 10, "y": 20},
        observed_focus_owner=seats[0].focus_owner,
    )
    receipt = run_multi_seat_hardware_soak(
        seats,
        [action],
        backpressure_signals=[signal],
    )
    assert receipt.backpressure_triggered is True
    assert receipt.deferred_count == 1
    assert receipt.accepted_count == 0
    assert receipt.action_results[0].deferred is True
    assert receipt.action_results[0].accepted is False


def test_honesty_ladder_separation() -> None:
    seats = _two_seats()
    action = HardwareAction(
        action_id="hl-1",
        seat_id=seats[0].seat_id,
        kind="key_press",
        target_window=seats[0].focus_owner,
        payload={"key": "enter"},
        observed_focus_owner=seats[0].focus_owner,
    )

    sim_receipt = run_multi_seat_hardware_soak(
        seats,
        [action],
        simulated=True,
        live_hardware_verified=True,
    )
    assert sim_receipt.evidence_kind == "unit_verified"

    live_receipt = run_multi_seat_hardware_soak(
        seats,
        [action],
        simulated=False,
        live_hardware_verified=True,
    )
    assert live_receipt.evidence_kind == "live_verified"


def test_crucible_wrapper_wiring() -> None:
    seats = _two_seats()
    actions = _all_hardware_actions()
    receipt = run_multi_seat_hardware_soak_crucible(
        seats,
        actions,
        simulated=True,
        live_hardware_verified=False,
    )
    assert receipt.ok is True
    assert receipt.evidence_kind == "unit_verified"
    assert receipt.seat_count == 2
    assert receipt.accepted_count == len(actions)
    assert receipt.zero_hollowing_verified is True
