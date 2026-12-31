"""Behavioral parity tests for multi-seat HDESK isolation, focus-free routing,
atomic human-input preemption yield, and lease expiry reclamation under churn.
"""

from __future__ import annotations

from fractalpus.ghost_hands.native_focus_guard_bridge import evaluate_focus_guard_stdlib
from fractalpus.ghost_hands.native_hdesk_lease_bridge import (
    validate_hdesk_leases_python,
)
from fractalpus.ghost_hands.native_yield_gate_bridge import evaluate_yield_gate_stdlib


def test_hdesk_concurrent_multi_seat_isolation_and_churn_reclaim() -> None:
    """Expired leases must be reclaimed without poisoning fresh seat acquisition."""
    now_ms = 5000
    leases = [
        {
            "lease_id": "seat-1-exp",
            "holder_cid": "cid-1",
            "desktop_name": "fp_desk_seat1",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 4999,
        },
        {
            "lease_id": "seat-1-boundary-exp",
            "holder_cid": "cid-1b",
            "desktop_name": "fp_desk_seat1",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 5000,
        },
        {
            "lease_id": "seat-1-reclaimed",
            "holder_cid": "cid-2",
            "desktop_name": "fp_desk_seat1",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 12000,
        },
        {
            "lease_id": "seat-1-dup",
            "holder_cid": "cid-3",
            "desktop_name": "fp_desk_seat1",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 15000,
        },
        {
            "lease_id": "seat-default-upper",
            "holder_cid": "cid-4",
            "desktop_name": "DEFAULT",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 15000,
        },
        {
            "lease_id": "seat-2-valid",
            "holder_cid": "cid-5",
            "desktop_name": "fp_desk_seat2",
            "window_station": "WinSta0",
            "isolated": True,
            "expires_at_ms": 15000,
        },
    ]

    resp = validate_hdesk_leases_python(now_ms, leases)
    assert resp["ok"] is True
    assert resp["accepted_count"] == 2
    assert resp["rejected_count"] == 4
    assert resp["reclaimed_expired_count"] == 2
    assert [item["lease_id"] for item in resp["accepted"]] == [
        "seat-1-reclaimed",
        "seat-2-valid",
    ]
    reasons = {item["lease_id"]: item["reason"] for item in resp["rejected"]}
    assert reasons["seat-1-exp"] == "ttl_expired"
    assert reasons["seat-1-boundary-exp"] == "ttl_expired"
    assert reasons["seat-1-dup"] == "duplicate_desktop"
    assert reasons["seat-default-upper"] == "non_isolated_default_desktop"


def test_focus_guard_focus_free_routing_and_same_seat_expiry() -> None:
    """Focus-free routing is allowed on isolated seats; expired own-seat lease is blocked."""
    base = {
        "foreground_hwnd": 100,
        "human_desktop_id": "desktop-human",
        "lease_owner": "seat-a",
        "lease_desktop_id": "desktop-seat-a",
        "lease_expires_at_ms": 9000,
        "last_human_input_ms": 1000,
        "seat_id": "seat-a",
        "desktop_id": "desktop-seat-a",
        "target_hwnd": 200,
        "requires_focus": False,
        "requested_at_ms": 5000,
        "cooldown_ms": 2000,
    }

    ok_verdict = evaluate_focus_guard_stdlib(base)
    assert ok_verdict["ok"] is True
    assert ok_verdict["allow"] is True
    assert ok_verdict["decision"] == "allow"

    # Targeting foreground hwnd without requires_focus stays allowed (focus-free)
    bg_same_hwnd = {**base, "target_hwnd": 100, "requires_focus": False}
    assert evaluate_focus_guard_stdlib(bg_same_hwnd)["allow"] is True

    # Targeting foreground hwnd with requires_focus is blocked
    fg_steal = {**base, "target_hwnd": 100, "requires_focus": True}
    fg_verdict = evaluate_focus_guard_stdlib(fg_steal)
    assert fg_verdict["allow"] is False
    assert fg_verdict["decision"] == "block_focus_steal"
    assert fg_verdict["reason_code"] == "TARGET_IS_FOREGROUND_HWND"

    # Same-seat expired lease must be blocked (leak-free expiry)
    expired_own = {**base, "lease_expires_at_ms": 5000}
    exp_verdict = evaluate_focus_guard_stdlib(expired_own)
    assert exp_verdict["allow"] is False
    assert exp_verdict["decision"] == "block_expired_input"
    assert exp_verdict["reason_code"] == "LEASE_EXPIRED"


def test_yield_gate_atomic_human_input_preemption() -> None:
    """Pause walls and recent human input preempt atomically and never downgrade."""
    # Recent human input triggers yield even with active lease
    yield_verdict = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": 150,
            "yield_threshold_ms": 2000,
            "emergency_stop": False,
            "tier_b_wall": False,
            "auth_wall": False,
            "payment_wall": False,
            "mfa_wall": False,
            "lease_active": True,
            "action_class": "hardware",
        }
    )
    assert yield_verdict["ok"] is True
    assert yield_verdict["allow"] is False
    assert yield_verdict["verdict"] == "yield"
    assert "RECENT_HUMAN_INPUT" in yield_verdict["reason_codes"]

    # Pause wall overrides yield atomically
    pause_verdict = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": 50,
            "yield_threshold_ms": 2000,
            "emergency_stop": True,
            "tier_b_wall": False,
            "auth_wall": False,
            "payment_wall": False,
            "mfa_wall": False,
            "lease_active": True,
            "action_class": "hardware",
        }
    )
    assert pause_verdict["allow"] is False
    assert pause_verdict["verdict"] == "pause"
    assert "EMERGENCY_STOP" in pause_verdict["reason_codes"]
    assert "RECENT_HUMAN_INPUT" in pause_verdict["reason_codes"]

    # Inactive lease yields gated hardware writes
    inactive_verdict = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": 5000,
            "yield_threshold_ms": 2000,
            "emergency_stop": False,
            "tier_b_wall": False,
            "auth_wall": False,
            "payment_wall": False,
            "mfa_wall": False,
            "lease_active": False,
            "action_class": "hardware",
        }
    )
    assert inactive_verdict["allow"] is False
    assert inactive_verdict["verdict"] == "yield"
    assert "LEASE_INACTIVE" in inactive_verdict["reason_codes"]
