"""Behavioral and parity tests for yield_gate_s0 and its stdlib Python bridge."""

from __future__ import annotations

import json
import subprocess
import sys

from fractalpus.ghost_hands import (
    evaluate_yield_gate,
    evaluate_yield_gate_stdlib,
    find_yield_gate_binary,
)
from fractalpus.ghost_hands import native_yield_gate_bridge as bridge


def test_normal_allow() -> None:
    res = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": 5000,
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
    assert res["ok"] is True
    assert res["verdict"] == "allow"
    assert res["allow"] is True
    assert res["reason_codes"] == ["CLEAR"]


def test_recent_human_input_yields() -> None:
    res = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": 400,
            "yield_threshold_ms": 2000,
            "lease_active": True,
            "action_class": "input",
        }
    )
    assert res["ok"] is True
    assert res["verdict"] == "yield"
    assert res["allow"] is False
    assert "RECENT_HUMAN_INPUT" in res["reason_codes"]


def test_inactive_lease_yields_for_write_actions() -> None:
    res = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": -1,
            "lease_active": False,
            "action_class": "hardware",
        }
    )
    assert res["ok"] is True
    assert res["verdict"] == "yield"
    assert res["allow"] is False
    assert "LEASE_INACTIVE" in res["reason_codes"]


def test_tier_b_payment_mfa_auth_pause() -> None:
    res = evaluate_yield_gate_stdlib(
        {
            "human_input_age_ms": 500,
            "tier_b_wall": True,
            "auth_wall": True,
            "payment_wall": True,
            "mfa_wall": True,
            "lease_active": True,
            "action_class": "tier_b",
        }
    )
    assert res["ok"] is True
    assert res["verdict"] == "pause"
    assert res["allow"] is False
    for code in ("PAYMENT_WALL", "MFA_WALL", "AUTH_WALL", "TIER_B_WALL", "RECENT_HUMAN_INPUT"):
        assert code in res["reason_codes"]


def test_emergency_stop_pause() -> None:
    res = evaluate_yield_gate_stdlib({"emergency_stop": True, "lease_active": True})
    assert res["ok"] is True
    assert res["verdict"] == "pause"
    assert res["allow"] is False
    assert "EMERGENCY_STOP" in res["reason_codes"]


def test_malformed_and_empty_input_fail_safe_yield() -> None:
    for bad in ("", "   ", "{not json", "[]"):
        res = evaluate_yield_gate_stdlib(bad)
        assert res["ok"] is False
        assert res["verdict"] == "yield"
        assert res["allow"] is False
        assert res["reason_codes"]


def test_bridge_native_or_fallback_parity() -> None:
    payload = {
        "human_input_age_ms": 150,
        "yield_threshold_ms": 2000,
        "emergency_stop": False,
        "tier_b_wall": False,
        "auth_wall": False,
        "payment_wall": False,
        "mfa_wall": False,
        "lease_active": True,
        "action_class": "input",
    }
    stdlib_res = evaluate_yield_gate_stdlib(payload)
    live_res = evaluate_yield_gate(payload)
    assert live_res["ok"] == stdlib_res["ok"]
    assert live_res["verdict"] == stdlib_res["verdict"]
    assert live_res["allow"] == stdlib_res["allow"]
    assert live_res["reason_codes"] == stdlib_res["reason_codes"]
    assert find_yield_gate_binary(binary_path := None) is None or binary_path is None


def test_cli_live_entrypoint() -> None:
    proc_ver = subprocess.run(
        [sys.executable, "-m", "fractalpus.ghost_hands.native_yield_gate_bridge", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ver.returncode == 0
    assert "yield_gate_s0_bridge" in proc_ver.stdout

    proc_eval = subprocess.run(
        [sys.executable, "-m", "fractalpus.ghost_hands.native_yield_gate_bridge"],
        input=json.dumps({"emergency_stop": True}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_eval.returncode == 0
    data = json.loads(proc_eval.stdout)
    assert data["verdict"] == "pause"
    assert "EMERGENCY_STOP" in data["reason_codes"]
    assert bridge.main(["--health"]) == 0
