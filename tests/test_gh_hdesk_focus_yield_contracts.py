"""Behavioral contract tests for Ghost Hands HDESK lease, focus-guard & yield-gate bridges.

Covers:
- ``native_hdesk_lease_bridge`` isolation, expiry, duplicate, malformed fail-closed, schema parity
- ``native_focus_guard_bridge`` zero-focus-steal, human-input yield, lease conflict/expiry, CLI
- ``native_yield_gate_bridge`` preemption priority, gated action classes, malformed fail-safe, CLI
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fractalpus.ghost_hands import native_focus_guard_bridge as focus_mod
from fractalpus.ghost_hands import native_hdesk_lease_bridge as hdesk_mod
from fractalpus.ghost_hands import native_yield_gate_bridge as yield_mod


def _valid_lease(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "lease_id": "lease-1",
        "holder_cid": "cid-l3-1",
        "desktop_name": "Fractalpus_GH_iso_1",
        "window_station": "WinSta0",
        "isolated": True,
        "expires_at_ms": 10_000,
    }
    base.update(overrides)
    return base


class TestHdeskLeaseBridge:
    def test_valid_isolated_lease_accepted_with_schema_parity(self) -> None:
        result = hdesk_mod.validate_hdesk_leases(5_000, [_valid_lease()], force_python=True)
        assert result["ok"] is True
        assert result["backend"] == "python_fallback"
        assert result["engine"] == hdesk_mod.ENGINE_NAME
        assert result["now_ms"] == 5_000
        assert result["accepted_count"] == 1
        assert result["rejected_count"] == 0
        verdict = result["accepted"][0]
        assert verdict["valid"] is True
        assert verdict["reason"] == "isolated_valid"
        assert verdict["desktop_name"] == "Fractalpus_GH_iso_1"

    @pytest.mark.parametrize("desktop_name", ["", "   ", "default", "Default", "DEFAULT", " Default "])
    def test_rejects_empty_and_default_desktops(self, desktop_name: str) -> None:
        reason = hdesk_mod.classify_hdesk_lease(_valid_lease(desktop_name=desktop_name), 5_000)
        assert reason == "non_isolated_default_desktop"

    def test_rejects_non_isolated_expired_and_duplicate_leases(self) -> None:
        leases = [
            _valid_lease(lease_id="l-ok", desktop_name="GH_Iso_A"),
            _valid_lease(lease_id="l-dup", desktop_name="GH_Iso_A"),
            _valid_lease(lease_id="l-noniso", desktop_name="GH_Iso_B", isolated=False),
            _valid_lease(lease_id="l-exp", desktop_name="GH_Iso_C", expires_at_ms=5_000),
            _valid_lease(lease_id="l-bad-ttl", desktop_name="GH_Iso_D", expires_at_ms="not-an-int"),
        ]
        result = hdesk_mod.validate_hdesk_leases(5_000, leases, force_python=True)
        assert result["accepted_count"] == 1
        assert result["rejected_count"] == 4
        reasons = {item["lease_id"]: item["reason"] for item in result["rejected"]}
        assert reasons["l-dup"] == "duplicate_desktop"
        assert reasons["l-noniso"] == "not_isolated"
        assert reasons["l-exp"] == "ttl_expired"
        assert reasons["l-bad-ttl"] == "ttl_expired"

    def test_rejects_non_dict_lease_without_crashing(self) -> None:
        result = hdesk_mod.validate_hdesk_leases(5_000, ["bad-entry", _valid_lease()], force_python=True)  # type: ignore[list-item]
        assert result["accepted_count"] == 1
        assert result["rejected_count"] == 1
        assert result["rejected"][0]["valid"] is False

    def test_self_test_fallback(self) -> None:
        res = hdesk_mod.self_test(force_python=True)
        assert res["ok"] is True
        assert res["engine"] == hdesk_mod.ENGINE_NAME
        assert res["version"] == hdesk_mod.ENGINE_VERSION


class TestFocusGuardBridge:
    def test_allow_when_isolated_and_clear(self) -> None:
        verdict = focus_mod.evaluate_focus_guard_stdlib(
            {
                "foreground_hwnd": 100,
                "human_desktop_id": "Default",
                "lease_owner": "seat-a",
                "lease_desktop_id": "GH_Iso_A",
                "lease_expires_at_ms": 20_000,
                "last_human_input_ms": 1_000,
                "seat_id": "seat-a",
                "desktop_id": "GH_Iso_A",
                "target_hwnd": 200,
                "requires_focus": True,
                "requested_at_ms": 10_000,
            }
        )
        assert verdict["ok"] is True
        assert verdict["allow"] is True
        assert verdict["decision"] == "allow"
        assert verdict["reason_code"] == "CLEAR"

    def test_blocks_focus_steal_on_foreground_hwnd_and_human_desktop(self) -> None:
        fg = focus_mod.evaluate_focus_guard_stdlib(
            {
                "foreground_hwnd": 100,
                "target_hwnd": 100,
                "requires_focus": True,
                "requested_at_ms": 10_000,
            }
        )
        assert fg["allow"] is False
        assert fg["decision"] == "block_focus_steal"
        assert fg["reason_code"] == "TARGET_IS_FOREGROUND_HWND"

        hd = focus_mod.evaluate_focus_guard_stdlib(
            {
                "human_desktop_id": "Default",
                "desktop_id": "Default",
                "requires_focus": True,
                "requested_at_ms": 10_000,
            }
        )
        assert hd["allow"] is False
        assert hd["decision"] == "block_focus_steal"
        assert hd["reason_code"] == "FOCUS_ON_HUMAN_DESKTOP"

    def test_yields_on_recent_human_input_and_blocks_lease_conflict_or_expiry(self) -> None:
        recent = focus_mod.evaluate_focus_guard_stdlib(
            {
                "last_human_input_ms": 9_500,
                "requested_at_ms": 10_000,
                "cooldown_ms": 2_000,
            }
        )
        assert recent["decision"] == "yield_human"
        assert recent["allow"] is False

        conflict = focus_mod.evaluate_focus_guard_stdlib(
            {
                "lease_owner": "seat-b",
                "seat_id": "seat-a",
                "lease_expires_at_ms": 20_000,
                "requested_at_ms": 10_000,
            }
        )
        assert conflict["decision"] == "block_lease_conflict"
        assert conflict["allow"] is False

        expired = focus_mod.evaluate_focus_guard_stdlib(
            {
                "lease_owner": "seat-b",
                "seat_id": "seat-a",
                "lease_expires_at_ms": 10_000,
                "requested_at_ms": 10_000,
            }
        )
        assert expired["decision"] == "block_expired_input"
        assert expired["reason_code"] == "LEASE_EXPIRED"

    @pytest.mark.parametrize("bad_input", ["", "   ", "{bad json", "[]", {"requested_at_ms": "nope"}])
    def test_fail_safe_on_malformed_or_empty_input(self, bad_input: object) -> None:
        verdict = focus_mod.evaluate_focus_guard_stdlib(bad_input)  # type: ignore[arg-type]
        assert verdict["ok"] is False
        assert verdict["allow"] is False
        assert verdict["decision"] == "block_expired_input"

    def test_cli_version_and_health(self) -> None:
        v = subprocess.run(
            [sys.executable, "-m", "fractalpus.ghost_hands.native_focus_guard_bridge", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert v.returncode == 0
        assert "focus_guard_s0_bridge" in v.stdout

        h = subprocess.run(
            [sys.executable, "-m", "fractalpus.ghost_hands.native_focus_guard_bridge", "--health"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert h.returncode == 0
        assert json.loads(h.stdout)["ok"] is True


class TestYieldGateBridge:
    def test_allow_when_clear(self) -> None:
        res = yield_mod.evaluate_yield_gate_stdlib(
            {
                "human_input_age_ms": 5_000,
                "lease_active": True,
                "action_class": "input",
            }
        )
        assert res["ok"] is True
        assert res["allow"] is True
        assert res["verdict"] == "allow"
        assert res["reason_codes"] == ["CLEAR"]

    @pytest.mark.parametrize(
        "flag,code",
        [
            ("emergency_stop", "EMERGENCY_STOP"),
            ("payment_wall", "PAYMENT_WALL"),
            ("mfa_wall", "MFA_WALL"),
            ("auth_wall", "AUTH_WALL"),
            ("tier_b_wall", "TIER_B_WALL"),
        ],
    )
    def test_pause_takes_priority_over_yield(self, flag: str, code: str) -> None:
        res = yield_mod.evaluate_yield_gate_stdlib(
            {
                flag: True,
                "human_input_age_ms": 100,
                "lease_active": False,
                "action_class": "input",
            }
        )
        assert res["verdict"] == "pause"
        assert res["allow"] is False
        assert code in res["reason_codes"]

    def test_yield_on_recent_human_input_and_inactive_lease_for_gated_actions(self) -> None:
        recent = yield_mod.evaluate_yield_gate_stdlib(
            {"human_input_age_ms": 500, "yield_threshold_ms": 2_000, "lease_active": True}
        )
        assert recent["verdict"] == "yield"
        assert "RECENT_HUMAN_INPUT" in recent["reason_codes"]

        inactive = yield_mod.evaluate_yield_gate_stdlib(
            {"human_input_age_ms": 5_000, "lease_active": False, "action_class": "hardware"}
        )
        assert inactive["verdict"] == "yield"
        assert "LEASE_INACTIVE" in inactive["reason_codes"]

    @pytest.mark.parametrize("bad_input", ["", "   ", "{bad json", "[]", {"human_input_age_ms": "nope"}])
    def test_fail_safe_yield_on_malformed_or_empty_input(self, bad_input: object) -> None:
        res = yield_mod.evaluate_yield_gate_stdlib(bad_input)  # type: ignore[arg-type]
        assert res["ok"] is False
        assert res["allow"] is False
        assert res["verdict"] == "yield"

    def test_cli_version_and_health(self) -> None:
        v = subprocess.run(
            [sys.executable, "-m", "fractalpus.ghost_hands.native_yield_gate_bridge", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert v.returncode == 0
        assert "yield_gate_s0_bridge" in v.stdout

        h = subprocess.run(
            [sys.executable, "-m", "fractalpus.ghost_hands.native_yield_gate_bridge", "--health"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert h.returncode == 0
        assert json.loads(h.stdout)["ok"] is True
