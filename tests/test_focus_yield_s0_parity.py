"""Behavioral preemption parity tests for Pure-Blood focus_guard_s0 and yield_gate_s0."""

from __future__ import annotations

from typing import Any

import pytest

from fractalpus.ghost_hands.native_focus_guard_bridge import (
    evaluate_focus_guard,
    evaluate_focus_guard_stdlib,
    find_focus_guard_binary,
)
from fractalpus.ghost_hands.native_yield_gate_bridge import (
    evaluate_yield_gate,
    evaluate_yield_gate_stdlib,
    find_yield_gate_binary,
)


def _strip_backend(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "backend"}


def _base_focus_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "foreground_hwnd": 100,
        "human_desktop_id": "desktop-human",
        "lease_owner": "seat-a",
        "lease_desktop_id": "desktop-agent",
        "lease_expires_at_ms": 9000,
        "last_human_input_ms": 1000,
        "seat_id": "seat-a",
        "desktop_id": "desktop-agent",
        "target_hwnd": 200,
        "requires_focus": True,
        "requested_at_ms": 5000,
        "cooldown_ms": 2000,
    }
    base.update(overrides)
    return base


def _base_yield_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "human_input_age_ms": 5000,
        "yield_threshold_ms": 2000,
        "emergency_stop": False,
        "tier_b_wall": False,
        "auth_wall": False,
        "payment_wall": False,
        "mfa_wall": False,
        "lease_active": True,
        "action_class": "input",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("overrides", "expected_decision", "expected_reason", "expected_allow"),
    [
        ({}, "allow", "CLEAR", True),
        ({"target_hwnd": 100}, "block_focus_steal", "TARGET_IS_FOREGROUND_HWND", False),
        (
            {"desktop_id": "desktop-human", "lease_desktop_id": "desktop-human"},
            "block_focus_steal",
            "FOCUS_ON_HUMAN_DESKTOP",
            False,
        ),
        ({"last_human_input_ms": 4500}, "yield_human", "RECENT_HUMAN_INPUT", False),
        ({"last_human_input_ms": 3000, "cooldown_ms": 2000}, "allow", "CLEAR", True),
        (
            {"lease_owner": "seat-other", "lease_expires_at_ms": 8000},
            "block_lease_conflict",
            "LEASE_CONFLICT",
            False,
        ),
        (
            {"lease_owner": "seat-other", "lease_expires_at_ms": 5000},
            "block_expired_input",
            "LEASE_EXPIRED",
            False,
        ),
        (
            {"lease_desktop_id": "desktop-other"},
            "block_lease_conflict",
            "DESKTOP_ISOLATION_MISMATCH",
            False,
        ),
        ({"requested_at_ms": -1}, "block_expired_input", "INVALID_TIMESTAMP", False),
    ],
)
def test_focus_guard_stdlib_and_native_parity(
    overrides: dict[str, Any],
    expected_decision: str,
    expected_reason: str,
    expected_allow: bool,
) -> None:
    payload = _base_focus_payload(**overrides)
    stdlib_res = evaluate_focus_guard_stdlib(payload)
    assert stdlib_res["ok"] is True
    assert stdlib_res["decision"] == expected_decision
    assert stdlib_res["reason_code"] == expected_reason
    assert stdlib_res["allow"] is expected_allow

    native_res = evaluate_focus_guard(payload)
    assert _strip_backend(native_res) == _strip_backend(stdlib_res)


@pytest.mark.parametrize(
    ("raw_input", "expected_reason"),
    [
        ("", "EMPTY_INPUT"),
        ("   \n  ", "EMPTY_INPUT"),
        ("{not-json", "MALFORMED_INPUT"),
    ],
)
def test_focus_guard_fail_closed_defaults(raw_input: str, expected_reason: str) -> None:
    stdlib_res = evaluate_focus_guard_stdlib(raw_input)
    assert stdlib_res["ok"] is False
    assert stdlib_res["allow"] is False
    assert stdlib_res["decision"] == "block_expired_input"
    assert stdlib_res["reason_code"] == expected_reason

    native_res = evaluate_focus_guard(raw_input)
    assert _strip_backend(native_res) == _strip_backend(stdlib_res)


@pytest.mark.parametrize(
    ("overrides", "expected_verdict", "expected_reason", "expected_allow"),
    [
        ({}, "allow", "CLEAR", True),
        ({"human_input_age_ms": 250}, "yield", "RECENT_HUMAN_INPUT", False),
        ({"human_input_age_ms": 2000}, "allow", "CLEAR", True),
        ({"emergency_stop": True, "human_input_age_ms": 100}, "pause", "EMERGENCY_STOP", False),
        ({"payment_wall": True}, "pause", "PAYMENT_WALL", False),
        ({"mfa_wall": True}, "pause", "MFA_WALL", False),
        ({"auth_wall": True}, "pause", "AUTH_WALL", False),
        ({"action_class": "tier_b"}, "pause", "TIER_B_WALL", False),
        ({"lease_active": False, "action_class": "hardware"}, "yield", "LEASE_INACTIVE", False),
        ({"lease_active": False, "action_class": "read"}, "allow", "CLEAR", True),
    ],
)
def test_yield_gate_stdlib_and_native_parity(
    overrides: dict[str, Any],
    expected_verdict: str,
    expected_reason: str,
    expected_allow: bool,
) -> None:
    payload = _base_yield_payload(**overrides)
    stdlib_res = evaluate_yield_gate_stdlib(payload)
    assert stdlib_res["ok"] is True
    assert stdlib_res["verdict"] == expected_verdict
    assert stdlib_res["reason_codes"][0] == expected_reason
    assert stdlib_res["allow"] is expected_allow

    native_res = evaluate_yield_gate(payload)
    assert _strip_backend(native_res) == _strip_backend(stdlib_res)


@pytest.mark.parametrize(
    ("raw_input", "expected_reason"),
    [
        ("", "EMPTY_INPUT"),
        ("   \n  ", "EMPTY_INPUT"),
        ("{not-json", "MALFORMED_INPUT"),
    ],
)
def test_yield_gate_fail_closed_defaults(raw_input: str, expected_reason: str) -> None:
    stdlib_res = evaluate_yield_gate_stdlib(raw_input)
    assert stdlib_res["ok"] is False
    assert stdlib_res["allow"] is False
    assert stdlib_res["verdict"] == "yield"
    assert stdlib_res["human_input_age_ms"] == -1
    assert stdlib_res["reason_codes"] == [expected_reason]

    native_res = evaluate_yield_gate(raw_input)
    assert _strip_backend(native_res) == _strip_backend(stdlib_res)


def test_native_binary_discovery_smoke() -> None:
    focus_bin = find_focus_guard_binary()
    yield_bin = find_yield_gate_binary()
    if focus_bin is None or yield_bin is None:
        pytest.skip("focus_guard_s0 or yield_gate_s0 native binary not built in this environment")
    assert focus_bin.is_file()
    assert yield_bin.is_file()
