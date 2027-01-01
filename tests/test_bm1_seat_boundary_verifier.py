"""Behavioral tests for Canon Law 1 seat boundary & window-ownership verifier."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.ghost_hands.desktop_seat_guard import (
    SEAT_STATE_ACTIVE,
    DesktopSeatGuard,
)
from fractalpus.ghost_hands.seat_boundary_verifier import (
    REASON_CROSS_DESKTOP_VIOLATION,
    REASON_CROSS_SEAT_VIOLATION,
    REASON_DESKTOP_1_VIOLATION,
    REASON_INVALID_DESKTOP_INDEX,
    REASON_INVALID_WINDOW_ID,
    REASON_MISSING_SEAT_ID,
    REASON_MISSING_WINDOW_ID,
    REASON_OK,
    verify_seat_boundary,
)


def _fixed_clock() -> float:
    return 1_700_000_000.0


def test_valid_same_seat_isolated_desktop() -> None:
    verdict = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id="0x0012A4",
        target_seat_id="seat-alpha",
        target_desktop_index=2,
        action_kind="mouse_click",
        clock=_fixed_clock,
    )
    assert verdict.allowed is True
    assert verdict.reason_code == REASON_OK
    assert verdict.target_window_id == "0x0012A4"
    assert verdict.target_seat_id == "seat-alpha"
    assert verdict.target_desktop_index == 2
    assert verdict.timestamp == 1_700_000_000.0


def test_cross_seat_violation_fails_closed() -> None:
    verdict = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id=4201,
        target_seat_id="seat-beta",
        target_desktop_index=2,
        clock=_fixed_clock,
    )
    assert verdict.allowed is False
    assert verdict.reason_code == REASON_CROSS_SEAT_VIOLATION


def test_desktop_1_violation_target_and_leased() -> None:
    target_violation = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id="win-1",
        target_seat_id="seat-alpha",
        target_desktop_index=1,
        clock=_fixed_clock,
    )
    assert target_violation.allowed is False
    assert target_violation.reason_code == REASON_DESKTOP_1_VIOLATION

    leased_violation = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=1,
        target_window_id="win-1",
        target_seat_id="seat-alpha",
        target_desktop_index=2,
        clock=_fixed_clock,
    )
    assert leased_violation.allowed is False
    assert leased_violation.reason_code == REASON_DESKTOP_1_VIOLATION


def test_cross_desktop_violation_fails_closed() -> None:
    verdict = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id="win-9",
        target_seat_id="seat-alpha",
        target_desktop_index=3,
        clock=_fixed_clock,
    )
    assert verdict.allowed is False
    assert verdict.reason_code == REASON_CROSS_DESKTOP_VIOLATION


def test_missing_and_invalid_window_id() -> None:
    missing = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id=None,
        require_window_id=True,
        clock=_fixed_clock,
    )
    assert missing.allowed is False
    assert missing.reason_code == REASON_MISSING_WINDOW_ID

    for bad_id in ("", "   ", 0, -5, True):
        bad = verify_seat_boundary(
            leased_seat_id="seat-alpha",
            leased_desktop_index=2,
            target_window_id=bad_id,
            clock=_fixed_clock,
        )
        assert bad.allowed is False
        assert bad.reason_code == REASON_INVALID_WINDOW_ID


def test_missing_seat_id_and_invalid_desktop_index() -> None:
    no_seat = verify_seat_boundary(
        leased_seat_id="   ",
        leased_desktop_index=2,
        target_window_id="win-1",
        clock=_fixed_clock,
    )
    assert no_seat.allowed is False
    assert no_seat.reason_code == REASON_MISSING_SEAT_ID

    bad_idx = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id="win-1",
        target_desktop_index=True,
        clock=_fixed_clock,
    )
    assert bad_idx.allowed is False
    assert bad_idx.reason_code == REASON_INVALID_DESKTOP_INDEX


def test_atomic_receipt_persistence(tmp_path: Path) -> None:
    receipt = tmp_path / "nested" / "seat_boundary_receipt.json"
    verdict = verify_seat_boundary(
        leased_seat_id="seat-alpha",
        leased_desktop_index=2,
        target_window_id="win-7",
        target_seat_id="seat-alpha",
        target_desktop_index=2,
        action_kind="key_press",
        receipt_path=receipt,
        clock=_fixed_clock,
    )
    assert verdict.allowed is True
    assert receipt.is_file()
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["allowed"] is True
    assert payload["reason_code"] == REASON_OK
    assert payload["target_window_id"] == "win-7"
    assert payload["leased_seat_id"] == "seat-alpha"
    assert payload["details"]["action_kind"] == "key_press"


def test_desktop_seat_guard_integration(tmp_path: Path) -> None:
    guard = DesktopSeatGuard(
        seat_id="seat-gamma",
        desktop_index=3,
        require_isolated_desktop=True,
        clock=_fixed_clock,
        initial_state=SEAT_STATE_ACTIVE,
    )
    # Backward-compatible call without boundary kwargs still works.
    compat = guard.check_hardware_action("mouse_move", x=10, y=20)
    assert compat.allowed is True

    # Valid ownership check persists receipt and allows action.
    receipt = tmp_path / "guard_receipt.json"
    ok = guard.check_hardware_action(
        "mouse_click",
        x=10,
        y=20,
        target_window_id="win-42",
        target_seat_id="seat-gamma",
        target_desktop_index=3,
        require_window_ownership=True,
        boundary_receipt_path=receipt,
    )
    assert ok.allowed is True
    assert receipt.is_file()

    # Cross-seat call fails closed.
    cross = guard.check_hardware_action(
        "mouse_click",
        x=10,
        y=20,
        target_window_id="win-42",
        target_seat_id="seat-other",
        target_desktop_index=3,
        require_window_ownership=True,
    )
    assert cross.allowed is False
    assert cross.reason_code == REASON_CROSS_SEAT_VIOLATION

    # Missing window ID when ownership is required fails closed.
    missing = guard.check_hardware_action(
        "key_press",
        require_window_ownership=True,
    )
    assert missing.allowed is False
    assert missing.reason_code == REASON_MISSING_WINDOW_ID
