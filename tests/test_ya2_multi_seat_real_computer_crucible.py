"""Behavioral tests for the Gen-2 multi-seat real-computer crucible."""

from __future__ import annotations

import pytest

from fractalpus.crucibles.live_contract_canaries import (
    _check_multi_seat_real_computer_crucible,
)
from fractalpus.crucibles.multi_seat_real_computer_crucible import (
    TIER_B_CATEGORIES,
    SeatLease,
    TierBAction,
    detect_seat_bleed,
    evaluate_tier_b_action,
    resolve_evidence_kind,
    run_multi_seat_canary,
    run_multi_seat_crucible,
)


def _clean_seats() -> list[SeatLease]:
    return [
        SeatLease(
            seat_id="seat-a",
            focus_owner="win-alpha",
            input_lease_owner="hid-alpha",
            audio_sink_owner="sink-alpha",
        ),
        SeatLease(
            seat_id="seat-b",
            focus_owner="win-beta",
            input_lease_owner="hid-beta",
            audio_sink_owner="sink-beta",
        ),
        SeatLease(
            seat_id="seat-c",
            focus_owner="win-gamma",
            input_lease_owner="hid-gamma",
            audio_sink_owner="sink-gamma",
        ),
    ]


def _tier_b_category() -> str:
    return next(iter(sorted(TIER_B_CATEGORIES)))


def test_clean_multi_seat_isolation() -> None:
    seats = _clean_seats()
    assert detect_seat_bleed(seats) == []
    receipt = run_multi_seat_crucible(seats, simulated=True, live_hardware_verified=False)
    assert receipt.ok is True
    assert receipt.bleed_events == ()


def test_focus_bleed_detection() -> None:
    seats = _clean_seats()
    seats[1] = SeatLease(
        seat_id="seat-b",
        focus_owner="win-alpha",
        input_lease_owner="hid-beta",
        audio_sink_owner="sink-beta",
    )
    events = detect_seat_bleed(seats)
    assert len(events) == 1
    assert events[0].channel == "focus"
    assert events[0].seats == ("seat-a", "seat-b")


def test_input_bleed_detection() -> None:
    seats = _clean_seats()
    seats[2] = SeatLease(
        seat_id="seat-c",
        focus_owner="win-gamma",
        input_lease_owner="hid-alpha",
        audio_sink_owner="sink-gamma",
    )
    events = detect_seat_bleed(seats)
    assert len(events) == 1
    assert events[0].channel == "input"
    assert events[0].seats == ("seat-a", "seat-c")


def test_audio_bleed_detection() -> None:
    seats = _clean_seats()
    seats[2] = SeatLease(
        seat_id="seat-c",
        focus_owner="win-gamma",
        input_lease_owner="hid-gamma",
        audio_sink_owner="sink-beta",
    )
    events = detect_seat_bleed(seats)
    assert len(events) == 1
    assert events[0].channel == "audio"
    assert events[0].seats == ("seat-b", "seat-c")


def test_tier_b_pause_without_consent() -> None:
    action = TierBAction(
        action_id="act-1",
        seat_id="seat-a",
        category=_tier_b_category(),
        description="Tier B action awaiting consent",
        consent_approved=None,
    )
    tx = evaluate_tier_b_action(action)
    assert tx.to_state == "paused_for_consent"


def test_tier_b_explicit_denial() -> None:
    action = TierBAction(
        action_id="act-2",
        seat_id="seat-a",
        category=_tier_b_category(),
        description="Tier B action denied",
        consent_approved=False,
    )
    tx = evaluate_tier_b_action(action)
    assert tx.to_state == "denied"
    receipt = run_multi_seat_crucible(_clean_seats(), (action,), simulated=True)
    assert receipt.ok is False


@pytest.mark.parametrize("token", [None, "", "wrong-token"])
def test_tier_b_approval_missing_or_invalid_token_fails_closed(token: str | None) -> None:
    action = TierBAction(
        action_id="act-3",
        seat_id="seat-a",
        category=_tier_b_category(),
        description="Tier B action with bad token",
        consent_approved=True,
        consent_token=token,
    )
    valid_tokens = {"act-3": "tok-valid-3"}
    tx = evaluate_tier_b_action(action, valid_tokens=valid_tokens)
    assert tx.to_state == "denied"
    receipt = run_multi_seat_crucible(
        _clean_seats(),
        (action,),
        valid_tokens=valid_tokens,
        simulated=True,
    )
    assert receipt.ok is False


def test_tier_b_approval_with_valid_token_resumes() -> None:
    action = TierBAction(
        action_id="act-4",
        seat_id="seat-a",
        category=_tier_b_category(),
        description="Tier B action with valid token",
        consent_approved=True,
        consent_token="tok-valid-4",
    )
    valid_tokens = {"act-4": "tok-valid-4"}
    tx = evaluate_tier_b_action(action, valid_tokens=valid_tokens)
    assert tx.to_state == "resumed"
    receipt = run_multi_seat_crucible(
        _clean_seats(),
        (action,),
        valid_tokens=valid_tokens,
        simulated=True,
    )
    assert receipt.ok is True


def test_non_tier_b_action_resumes_autonomously() -> None:
    action = TierBAction(
        action_id="act-5",
        seat_id="seat-a",
        category="non_sensitive_tier_a_click",
        description="Tier A autonomous click",
        consent_approved=None,
    )
    tx = evaluate_tier_b_action(action)
    assert tx.reason == "tier_a_autonomous"
    assert tx.to_state == "resumed"


def test_honest_provenance_enforcement() -> None:
    assert resolve_evidence_kind(simulated=True, live_hardware_verified=True) != "live_verified"
    assert resolve_evidence_kind(simulated=True, live_hardware_verified=False) != "live_verified"
    assert resolve_evidence_kind(simulated=False, live_hardware_verified=False) != "live_verified"
    assert resolve_evidence_kind(simulated=False, live_hardware_verified=True) == "live_verified"


def test_run_multi_seat_canary_contract() -> None:
    result = run_multi_seat_canary()
    assert result["ok"] is True
    assert result["id"] == "multi_seat_real_computer_crucible"
    assert result["receipt"]["evidence_kind"] == "unit_verified"


def test_live_contract_canaries_wiring() -> None:
    result = _check_multi_seat_real_computer_crucible()
    assert result["id"] == "multi_seat_real_computer_crucible"
    assert result["ok"] is True
    assert result["receipt"]["evidence_kind"] == "unit_verified"
