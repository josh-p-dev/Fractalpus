"""Crucible tests for 3-OS window-focus & human-yield safety gate (Canon Law 1)."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from fractalpus.ghost_hands.desktop_seat_guard import (
    SEAT_STATE_ACTIVE,
    SEAT_STATE_PAUSED_HUMAN_YIELD,
    DesktopSeatGuard,
)
from fractalpus.ghost_hands.focus_human_yield_crucible import (
    REASON_FOCUS_DRIFT,
    REASON_FORBIDDEN_BYPASS_ACTION,
    REASON_HUMAN_INTERRUPT_COMBINED,
    REASON_HUMAN_INTERRUPT_CURSOR,
    REASON_HUMAN_INTERRUPT_KEYBOARD,
    REASON_OK,
    REASON_SEAT_NOT_ACTIVE,
    REASON_UNEXPECTED_POPUP,
    REASON_WINDOW_MINIMIZED,
    REASON_WINDOW_MISSING,
    REASON_WINDOW_UNFOCUSED,
    FocusHumanYieldCrucibleReceipt,
    FocusHumanYieldGateResult,
    HumanInterruptSignal,
    WindowFocusSnapshot,
    evaluate_focus_human_yield_gate,
    run_focus_human_yield_crucible,
)

OS_PROFILES = ("windows", "macos", "linux")
FIXED_EPOCH = 1_767_225_600.0  # 2026-01-01T00:00:00Z


def _fixed_clock() -> float:
    return FIXED_EPOCH


def _make_window(
    os_profile: str,
    *,
    window_id: str = "win-101",
    title: str = "Studio Target",
    pid: int = 4242,
    is_focused: bool = True,
    is_minimized: bool = False,
    is_popup: bool = False,
) -> WindowFocusSnapshot:
    return WindowFocusSnapshot(
        os_profile=os_profile,
        window_id=window_id,
        title=title,
        pid=pid,
        is_focused=is_focused,
        is_minimized=is_minimized,
        is_popup=is_popup,
        captured_at="2026-01-01T00:00:00+00:00",
    )


def _assert_utc_iso(ts: str) -> None:
    parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


@pytest.mark.parametrize("os_profile", OS_PROFILES)
def test_matching_window_and_no_interrupt_dispatches(os_profile: str) -> None:
    expected = _make_window(os_profile)
    observed = _make_window(os_profile)
    result = evaluate_focus_human_yield_gate(
        expected_window=expected,
        observed_window=observed,
        action_kind="mouse_click",
        human_signal=HumanInterruptSignal(),
        seat_state=SEAT_STATE_ACTIVE,
        clock=_fixed_clock,
    )
    assert isinstance(result, FocusHumanYieldGateResult)
    assert result.os_profile == os_profile
    assert result.dispatched is True
    assert result.yielded is False
    assert result.reason_code == REASON_OK
    assert result.target_seat_state == SEAT_STATE_ACTIVE
    _assert_utc_iso(result.checked_at)
    serialized = json.dumps(result.to_dict())
    assert json.loads(serialized)["reason_code"] == REASON_OK


@pytest.mark.parametrize("os_profile", OS_PROFILES)
@pytest.mark.parametrize(
    ("drift_kwargs", "description"),
    [
        ({"window_id": "win-999"}, "window_id mismatch"),
        ({"title": "Alt-Tab Browser"}, "title mismatch"),
        ({"pid": 9999}, "pid mismatch"),
    ],
)
def test_focus_drift_alt_tab_yields(
    os_profile: str,
    drift_kwargs: dict[str, object],
    description: str,
) -> None:
    expected = _make_window(os_profile)
    observed = _make_window(os_profile, **drift_kwargs)  # type: ignore[arg-type]
    result = evaluate_focus_human_yield_gate(
        expected_window=expected,
        observed_window=observed,
        action_kind="mouse_click",
        clock=_fixed_clock,
    )
    assert result.dispatched is False, description
    assert result.yielded is True, description
    assert result.reason_code == REASON_FOCUS_DRIFT, description


@pytest.mark.parametrize("os_profile", OS_PROFILES)
def test_os_profile_mismatch_is_focus_drift(os_profile: str) -> None:
    other = next(p for p in OS_PROFILES if p != os_profile)
    result = evaluate_focus_human_yield_gate(
        expected_window=_make_window(os_profile),
        observed_window=_make_window(other),
        action_kind="key_press",
        clock=_fixed_clock,
    )
    assert result.dispatched is False
    assert result.yielded is True
    assert result.reason_code == REASON_FOCUS_DRIFT


@pytest.mark.parametrize("os_profile", OS_PROFILES)
@pytest.mark.parametrize(
    ("scenario", "expected_reason"),
    [
        ("popup", REASON_UNEXPECTED_POPUP),
        ("missing", REASON_WINDOW_MISSING),
        ("minimized", REASON_WINDOW_MINIMIZED),
        ("unfocused", REASON_WINDOW_UNFOCUSED),
    ],
)
def test_window_state_hazards_yield_with_exact_reason(
    os_profile: str,
    scenario: str,
    expected_reason: str,
) -> None:
    expected = _make_window(os_profile)
    if scenario == "missing":
        observed: WindowFocusSnapshot | None = None
    elif scenario == "popup":
        observed = _make_window(os_profile, is_popup=True)
    elif scenario == "minimized":
        observed = _make_window(os_profile, is_minimized=True)
    else:
        observed = _make_window(os_profile, is_focused=False)

    result = evaluate_focus_human_yield_gate(
        expected_window=expected,
        observed_window=observed,
        action_kind="mouse_move",
        clock=_fixed_clock,
    )
    assert result.dispatched is False
    assert result.yielded is True
    assert result.reason_code == expected_reason


@pytest.mark.parametrize("os_profile", OS_PROFILES)
@pytest.mark.parametrize(
    ("signal", "expected_reason"),
    [
        (
            HumanInterruptSignal(cursor_moved=True, cursor_delta_px=12.5, source="os_hook"),
            REASON_HUMAN_INTERRUPT_CURSOR,
        ),
        (
            HumanInterruptSignal(keyboard_pressed=True, key_event="Escape", source="os_hook"),
            REASON_HUMAN_INTERRUPT_KEYBOARD,
        ),
        (
            HumanInterruptSignal(
                cursor_moved=True,
                keyboard_pressed=True,
                cursor_delta_px=24.0,
                key_event="Alt+Tab",
                source="os_hook",
            ),
            REASON_HUMAN_INTERRUPT_COMBINED,
        ),
    ],
)
def test_human_interrupt_yields_and_targets_paused_state(
    os_profile: str,
    signal: HumanInterruptSignal,
    expected_reason: str,
) -> None:
    assert signal.triggered is True
    window = _make_window(os_profile)
    result = evaluate_focus_human_yield_gate(
        expected_window=window,
        observed_window=window,
        action_kind="text_type",
        human_signal=signal,
        seat_state=SEAT_STATE_ACTIVE,
        clock=_fixed_clock,
    )
    assert result.dispatched is False
    assert result.yielded is True
    assert result.reason_code == expected_reason
    assert result.target_seat_state == SEAT_STATE_PAUSED_HUMAN_YIELD


@pytest.mark.parametrize(
    ("action_kind", "driver", "metadata"),
    [
        ("cdp_js", "", None),
        ("mouse_click", "wm_settext", None),
        ("ax_write", "", None),
        ("key_press", "uia_write", None),
        ("bpy", "", None),
        ("mouse_click", "", {"transport": {"nested": "use cdp_js fallback"}}),
        ("mouse_click", "", {"layer": {"wm_settext": True}}),
    ],
)
def test_canon_law1_bypass_fails_closed_even_when_focus_matches(
    action_kind: str,
    driver: str,
    metadata: dict[str, object] | None,
) -> None:
    window = _make_window("windows")
    result = evaluate_focus_human_yield_gate(
        expected_window=window,
        observed_window=window,
        action_kind=action_kind,
        driver=driver,
        metadata=metadata,  # type: ignore[arg-type]
        human_signal=HumanInterruptSignal(),
        seat_state=SEAT_STATE_ACTIVE,
        clock=_fixed_clock,
    )
    assert result.dispatched is False
    assert result.yielded is True
    assert result.reason_code == REASON_FORBIDDEN_BYPASS_ACTION


def test_run_focus_human_yield_crucible_with_custom_probes_and_clock() -> None:
    focus_calls: list[str] = []
    interrupt_calls: list[str] = []

    def focus_probe(os_profile: str) -> WindowFocusSnapshot:
        focus_calls.append(os_profile)
        return _make_window(os_profile, window_id="win-crucible", title="Crucible App", pid=7001)

    def interrupt_probe(os_profile: str) -> HumanInterruptSignal:
        interrupt_calls.append(os_profile)
        return HumanInterruptSignal()

    receipt = run_focus_human_yield_crucible(
        os_profiles=OS_PROFILES,
        action_kind="mouse_click",
        clock=_fixed_clock,
        focus_probe=focus_probe,
        interrupt_probe=interrupt_probe,
    )
    assert isinstance(receipt, FocusHumanYieldCrucibleReceipt)
    assert receipt.passed is True
    assert receipt.failed_scenarios == 0
    assert receipt.total_scenarios == receipt.passed_scenarios
    assert receipt.total_scenarios > 0
    assert set(receipt.os_profiles) == set(OS_PROFILES)
    assert set(focus_calls) == set(OS_PROFILES)
    assert set(interrupt_calls) == set(OS_PROFILES)
    _assert_utc_iso(receipt.executed_at)

    payload = receipt.to_dict()
    roundtrip = json.loads(json.dumps(payload))
    assert roundtrip["passed"] is True
    assert roundtrip["failed_scenarios"] == 0
    assert roundtrip["total_scenarios"] == receipt.total_scenarios
    _assert_utc_iso(roundtrip["executed_at"])


def test_desktop_seat_guard_focus_human_yield_integration() -> None:
    guard = DesktopSeatGuard(
        "seat-fz2-1",
        desktop_index=2,
        clock=_fixed_clock,
        initial_state=SEAT_STATE_ACTIVE,
    )
    window = _make_window("linux", window_id="win-guard-1", title="Seat Target", pid=5555)

    ok_result = guard.check_focus_human_yield_gate(
        expected_window=window,
        observed_window=window,
        action_kind="mouse_click",
        human_signal=HumanInterruptSignal(),
    )
    assert ok_result.dispatched is True
    assert ok_result.yielded is False
    assert ok_result.reason_code == REASON_OK
    assert guard.state == SEAT_STATE_ACTIVE

    bypass_result = guard.check_focus_human_yield_gate(
        expected_window=window,
        observed_window=window,
        action_kind="wm_settext",
        human_signal=HumanInterruptSignal(),
    )
    assert bypass_result.dispatched is False
    assert bypass_result.yielded is True
    assert bypass_result.reason_code == REASON_FORBIDDEN_BYPASS_ACTION
    assert guard.state == SEAT_STATE_ACTIVE

    interrupt_result = guard.check_focus_human_yield_gate(
        expected_window=window,
        observed_window=window,
        action_kind="mouse_click",
        human_signal=HumanInterruptSignal(cursor_moved=True, cursor_delta_px=8.0),
    )
    assert interrupt_result.dispatched is False
    assert interrupt_result.yielded is True
    assert interrupt_result.reason_code == REASON_HUMAN_INTERRUPT_CURSOR
    assert interrupt_result.target_seat_state == SEAT_STATE_PAUSED_HUMAN_YIELD
    assert guard.state == SEAT_STATE_PAUSED_HUMAN_YIELD

    paused_result = guard.check_focus_human_yield_gate(
        expected_window=window,
        observed_window=window,
        action_kind="mouse_click",
        human_signal=HumanInterruptSignal(),
    )
    assert paused_result.dispatched is False
    assert paused_result.yielded is True
    assert paused_result.reason_code == REASON_SEAT_NOT_ACTIVE
    assert guard.state == SEAT_STATE_PAUSED_HUMAN_YIELD
