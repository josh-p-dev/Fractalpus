"""Behavioral tests for short-TTL --arm-foreground CLI flag and safety_walls hints (#8101)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.commands import hands_cmd
from fractalpus.ghost_hands.safety_walls import (
    DEFAULT_FOREGROUND_COPILOT_TTL_SECONDS,
    SafetyWallGate,
)


def _make_gate(tmp_path: Path) -> SafetyWallGate:
    return SafetyWallGate(repo_root=tmp_path)


def test_unarmed_foreground_copilot_denial_cites_cli_flag(tmp_path: Path) -> None:
    gate = _make_gate(tmp_path)
    decision = gate.evaluate(
        "click",
        "button",
        surface="desktop",
        context={"desktop_tier": "foreground_copilot"},
    )
    assert decision.allowed is False
    assert decision.denial_reason == "foreground_copilot_not_armed"
    assert "--arm-foreground" in decision.reason
    assert "arm_foreground_copilot=True" not in decision.reason
    assert "--arm-foreground" in decision.handoff_hint


def test_arm_foreground_copilot_short_ttl_allows_then_expires(tmp_path: Path) -> None:
    gate = _make_gate(tmp_path)
    lease = gate.arm_foreground_copilot(
        ttl_seconds=15.0,
        foreground_window="hwnd-100",
        now=1000.0,
    )
    assert lease.ttl_seconds == 15.0
    assert lease.expires_at == 1015.0

    # Active within TTL and matching window handle.
    ok_decision = gate.evaluate(
        "click",
        "button",
        surface="desktop",
        context={
            "desktop_tier": "foreground_copilot",
            "current_foreground_window": "hwnd-100",
            "lease_now": 1010.0,
        },
    )
    assert ok_decision.allowed is True
    assert ok_decision.rule_id == "TIER_A_DESKTOP_COPILOT_ARMED"

    # Auto-disarms on TTL expiry.
    expired_decision = gate.evaluate(
        "click",
        "button",
        surface="desktop",
        context={
            "desktop_tier": "foreground_copilot",
            "current_foreground_window": "hwnd-100",
            "lease_now": 1015.0,
        },
    )
    assert expired_decision.allowed is False
    assert expired_decision.denial_reason == "foreground_copilot_expired"
    assert "--arm-foreground" in expired_decision.reason
    assert gate.get_foreground_copilot_lease() is None


def test_arm_foreground_copilot_auto_disarms_on_focus_loss(tmp_path: Path) -> None:
    gate = _make_gate(tmp_path)
    gate.arm_foreground_copilot(
        ttl_seconds=DEFAULT_FOREGROUND_COPILOT_TTL_SECONDS,
        foreground_window="hwnd-alpha",
        now=2000.0,
    )

    lost_decision = gate.evaluate(
        "click",
        "button",
        surface="desktop",
        context={
            "desktop_tier": "foreground_copilot",
            "current_foreground_window": "hwnd-beta",
            "lease_now": 2005.0,
        },
    )
    assert lost_decision.allowed is False
    assert lost_decision.denial_reason == "foreground_copilot_focus_lost"
    assert "--arm-foreground" in lost_decision.reason
    assert gate.get_foreground_copilot_lease() is None


def test_arm_foreground_copilot_python_kwarg_backwards_compat(tmp_path: Path) -> None:
    gate = _make_gate(tmp_path)
    decision = gate.evaluate(
        "click",
        "button",
        surface="desktop",
        context={"desktop_tier": "foreground_copilot"},
        arm_foreground_copilot=True,
    )
    assert decision.allowed is True


def test_arm_foreground_copilot_rejects_invalid_ttl(tmp_path: Path) -> None:
    gate = _make_gate(tmp_path)
    with pytest.raises(ValueError, match="positive finite"):
        gate.arm_foreground_copilot(ttl_seconds=0.0)
    with pytest.raises(ValueError, match="positive finite"):
        gate.arm_foreground_copilot(ttl_seconds=-5.0)


def test_hands_cli_parser_exposes_arm_foreground_flags() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    hands_cmd._register_hands_subparser(sub, command_name="hands")

    args_desktop = parser.parse_args(
        [
            "hands",
            "desktop",
            "--app",
            "sample-app",
            "--tier",
            "foreground_copilot",
            "--arm-foreground",
            "--arm-foreground-ttl",
            "20",
        ]
    )
    assert args_desktop.arm_foreground is True
    assert args_desktop.arm_foreground_ttl == 20.0

    args_policy = parser.parse_args(
        [
            "hands",
            "policy",
            "--action",
            "click",
            "--surface",
            "desktop",
            "--tier",
            "foreground_copilot",
            "--arm-foreground",
        ]
    )
    assert args_policy.arm_foreground is True
    assert args_policy.arm_foreground_ttl is None


def test_hands_cli_policy_enriches_denial_and_armed_payload(capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    hands_cmd._register_hands_subparser(sub, command_name="hands")

    args_denied = parser.parse_args(
        [
            "hands",
            "policy",
            "--action",
            "click",
            "--surface",
            "desktop",
            "--tier",
            "foreground_copilot",
            "--json",
        ]
    )
    fake_denied = {
        "ok": True,
        "allowed": False,
        "denial_reason": "foreground_copilot_not_armed",
    }

    with (
        patch.object(hands_cmd, "_load_autonomic_bootstrap", return_value=argparse.Namespace(
            evaluate_hands_policy=lambda **_kw: fake_denied,
        )),
    ):
        hands_cmd.cmd_hands(args_denied)
    denied_out = json.loads(capsys.readouterr().out)
    assert denied_out["error_code"] == "foreground_copilot_not_armed"
    assert "--arm-foreground" in denied_out["hint"]
    assert "--arm-foreground" in denied_out["valid_flags"]
    assert "--arm-foreground-ttl" in denied_out["valid_flags"]

    args_armed = parser.parse_args(
        [
            "hands",
            "policy",
            "--action",
            "click",
            "--surface",
            "desktop",
            "--tier",
            "foreground_copilot",
            "--arm-foreground",
            "--arm-foreground-ttl",
            "12",
            "--json",
        ]
    )
    captured_ctx: dict[str, object] = {}

    def _fake_eval(**kw: object) -> dict[str, object]:
        ctx = kw.get("context")
        if isinstance(ctx, dict):
            captured_ctx.update(ctx)
        return {"ok": True, "allowed": True}

    with (
        patch.object(hands_cmd, "_load_autonomic_bootstrap", return_value=argparse.Namespace(
            evaluate_hands_policy=_fake_eval,
        )),
    ):
        hands_cmd.cmd_hands(args_armed)
    armed_out = json.loads(capsys.readouterr().out)
    assert captured_ctx["arm_foreground"] is True
    assert captured_ctx["copilot_armed"] is True
    assert captured_ctx["arm_foreground_ttl"] == 12.0
    assert armed_out["arm_foreground"] is True
    assert armed_out["arm_foreground_ttl"] == 12.0
    assert "ttl_expiry" in armed_out["auto_disarm_on"]
    assert "focus_loss" in armed_out["auto_disarm_on"]
