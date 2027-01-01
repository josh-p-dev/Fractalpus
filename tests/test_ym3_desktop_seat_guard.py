"""Tests for YM-3 desktop_seat_guard.py and seat_runtime.py integration."""

from __future__ import annotations

import math

import pytest

from fractalpus.ghost_hands.desktop_seat_guard import (
    FORBIDDEN_BYPASS_ACTIONS,
    SEAT_STATE_ACTIVE,
    SEAT_STATE_FAULTED,
    SEAT_STATE_PAUSED_HUMAN_YIELD,
    SEAT_STATE_RELEASED,
    SEAT_STATE_UNINITIALIZED,
    SUPPORTED_INPUT_KINDS,
    DesktopSeatGuard,
    SeatGuardDecision,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError,
    NativeWindowsVirtualDesktopSeat,
)


def _fake_clock(start: float = 1000.0):
    now = {"t": start}

    def _tick() -> float:
        now["t"] += 1.0
        return now["t"]

    return _tick


def test_desktop_isolation_rejects_desktop_1_and_allows_desktop_2():
    guard = DesktopSeatGuard("seat-iso", clock=_fake_clock())
    d_bad = guard.validate_desktop_index(1)
    assert not d_bad.allowed
    assert d_bad.reason_code == "DESKTOP_1_ISOLATION_VIOLATION"
    assert d_bad.to_dict()["desktop_index"] == 1

    d_steal = guard.validate_desktop_index(2, allow_desktop_1_focus_steal=True)
    assert not d_steal.allowed
    assert d_steal.reason_code == "DESKTOP_1_FOCUS_STEAL_FORBIDDEN"

    d_bool = guard.validate_desktop_index(True)
    assert not d_bool.allowed
    assert d_bool.reason_code == "INVALID_DESKTOP_INDEX"

    d_ok = guard.validate_desktop_index(2)
    assert d_ok.allowed
    assert d_ok.reason_code == "OK"
    assert isinstance(d_ok, SeatGuardDecision)
    assert d_ok.to_dict()["allowed"] is True


def test_seat_lifecycle_valid_and_invalid_transitions():
    guard = DesktopSeatGuard("seat-life", desktop_index=2, clock=_fake_clock(500.0))
    assert guard.state == SEAT_STATE_UNINITIALIZED

    # Cannot jump straight from uninitialized to released
    bad = guard.transition(SEAT_STATE_RELEASED)
    assert not bad.allowed
    assert bad.reason_code == "INVALID_STATE_TRANSITION"
    assert guard.state == SEAT_STATE_UNINITIALIZED

    assert guard.transition(SEAT_STATE_ACTIVE, reason="boot").allowed
    assert guard.state == SEAT_STATE_ACTIVE

    assert guard.transition(SEAT_STATE_PAUSED_HUMAN_YIELD, reason="human").allowed
    assert guard.state == SEAT_STATE_PAUSED_HUMAN_YIELD

    assert guard.transition(SEAT_STATE_ACTIVE, reason="resume").allowed
    assert guard.state == SEAT_STATE_ACTIVE

    assert guard.transition(SEAT_STATE_RELEASED, reason="done").allowed
    assert guard.state == SEAT_STATE_RELEASED

    # Use after release must fail closed
    after_rel = guard.check_hardware_action("mouse_click", x=10, y=20)
    assert not after_rel.allowed
    assert after_rel.reason_code == "USE_AFTER_RELEASE"

    ax_after_rel = guard.check_ax_read_only()
    assert not ax_after_rel.allowed
    assert ax_after_rel.reason_code == "USE_AFTER_RELEASE"

    # Cannot transition out of released
    re_active = guard.transition(SEAT_STATE_ACTIVE)
    assert not re_active.allowed
    assert re_active.reason_code == "INVALID_STATE_TRANSITION"


def test_seat_faulted_terminal_state():
    guard = DesktopSeatGuard("seat-fault", desktop_index=3, clock=_fake_clock())
    assert guard.transition(SEAT_STATE_ACTIVE).allowed
    assert guard.transition(SEAT_STATE_FAULTED, reason="driver_crash").allowed
    assert guard.state == SEAT_STATE_FAULTED

    dec = guard.check_hardware_action("mouse_move", x=5, y=5)
    assert not dec.allowed
    assert dec.reason_code == "SEAT_FAULTED"

    dec2 = guard.transition(SEAT_STATE_RELEASED)
    assert not dec2.allowed
    assert dec2.reason_code == "INVALID_STATE_TRANSITION"


@pytest.mark.parametrize("bypass", sorted(FORBIDDEN_BYPASS_ACTIONS))
def test_canon_law_rejects_all_forbidden_bypass_actions(bypass: str):
    guard = DesktopSeatGuard("seat-canon", desktop_index=2, clock=_fake_clock())
    guard.transition(SEAT_STATE_ACTIVE)
    dec = guard.check_hardware_action(bypass)
    assert not dec.allowed
    assert dec.reason_code == "FORBIDDEN_BYPASS_ACTION"


def test_canon_law_rejects_cli_style_bypass_strings_and_metadata():
    guard = DesktopSeatGuard("seat-cli", desktop_index=2, clock=_fake_clock())
    guard.transition(SEAT_STATE_ACTIVE)

    for bad in ("app --headless_background", "daw --headless_renderproject", "curl https://example.com"):
        dec = guard.check_hardware_action(bad)
        assert not dec.allowed
        assert dec.reason_code == "FORBIDDEN_BYPASS_ACTION"

    meta_dec = guard.check_hardware_action("mouse_click", x=10, y=20, metadata={"driver": "cdp_js"})
    assert not meta_dec.allowed
    assert meta_dec.reason_code == "FORBIDDEN_BYPASS_ACTION"


def test_canon_law_enforces_read_only_ax():
    guard = DesktopSeatGuard("seat-ax", desktop_index=2, clock=_fake_clock())
    guard.transition(SEAT_STATE_ACTIVE)

    assert guard.check_ax_read_only().allowed
    assert guard.check_ax_read_only(allow_write=True).reason_code == "AX_WRITE_FORBIDDEN"
    assert guard.check_ax_read_only(mutate=True).reason_code == "AX_WRITE_FORBIDDEN"
    assert guard.check_ax_read_only(extra_kwargs={"set_value": True}).reason_code == "AX_WRITE_FORBIDDEN"


def test_hardware_input_coordinate_and_dimension_validation():
    guard = DesktopSeatGuard("seat-coord", desktop_index=2, clock=_fake_clock())
    guard.transition(SEAT_STATE_ACTIVE)

    for kind in SUPPORTED_INPUT_KINDS:
        assert guard.check_hardware_action(kind, x=10, y=20, screen_width=1920, screen_height=1080).allowed

    assert guard.check_hardware_action("mouse_click", x=True, y=20).reason_code == "INVALID_COORDINATE"
    assert guard.check_hardware_action("mouse_click", x=math.nan, y=20).reason_code == "INVALID_COORDINATE"
    assert guard.check_hardware_action("mouse_click", x=10, y=math.inf).reason_code == "INVALID_COORDINATE"
    assert guard.check_hardware_action("mouse_click", screen_width=-1).reason_code == "INVALID_SCREEN_DIMENSION"
    assert guard.check_hardware_action("mouse_click", screen_height=0).reason_code == "INVALID_SCREEN_DIMENSION"
    assert guard.check_hardware_action("unknown_kind").reason_code == "UNSUPPORTED_INPUT_KIND"


def test_seat_runtime_integration_wires_guard():
    seat = NativeWindowsVirtualDesktopSeat(desktop_index=2)
    assert seat.guard.state == SEAT_STATE_ACTIVE

    with pytest.raises(CanonLawViolationError):
        seat.send_hardware_input({"kind": "bpy"})

    with pytest.raises(CanonLawViolationError):
        seat.send_hardware_input({"kind": "app --headless_background"})

    seat.close()
    assert seat.guard.state == SEAT_STATE_RELEASED
