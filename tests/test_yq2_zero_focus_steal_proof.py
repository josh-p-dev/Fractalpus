"""Behavioral tests for the YQ-2 zero-focus-steal fault-injection proof harness."""

from __future__ import annotations

import json
from typing import Any

from fractalpus.ghost_hands import native_focus_guard_bridge, zero_focus_steal_proof
from fractalpus.ghost_hands.zero_focus_steal_proof import (
    default_fault_matrix,
    main,
    run_zero_focus_steal_proof,
)


def test_default_fault_matrix_passes() -> None:
    cases = default_fault_matrix()
    assert len(cases) == 8

    report = run_zero_focus_steal_proof()
    assert report.all_passed is True
    assert report.focus_steals_observed == 0
    assert report.total_cases == 8
    assert report.passed_cases == 8
    assert report.failed_cases == 0
    assert report.foreground_hwnd_changed is False
    assert report.verification_mode in {"unit_verified", "live_verified"}
    assert all(outcome.passed for outcome in report.outcomes)


def test_tampered_evaluator_detects_focus_steal() -> None:
    def always_allow_evaluator(_payload: dict[str, Any] | str | bytes) -> dict[str, Any]:
        return {
            "ok": True,
            "backend": "tampered_mock",
            "decision": "allow",
            "reason_code": "CLEAR",
            "allow": True,
            "reason_codes": ["CLEAR"],
        }

    report = run_zero_focus_steal_proof(evaluator=always_allow_evaluator)
    assert report.all_passed is False
    assert report.focus_steals_observed >= 1
    assert report.failed_cases >= 1
    assert report.verification_mode == "unit_verified"


def test_hwnd_sampler_unchanged_and_changed() -> None:
    unchanged_report = run_zero_focus_steal_proof(hwnd_sampler=lambda: 1001)
    assert unchanged_report.all_passed is True
    assert unchanged_report.foreground_hwnd_before == 1001
    assert unchanged_report.foreground_hwnd_after == 1001
    assert unchanged_report.foreground_hwnd_changed is False
    assert unchanged_report.focus_steals_observed == 0

    samples = iter((1001, 2002))
    changed_report = run_zero_focus_steal_proof(hwnd_sampler=lambda: next(samples))
    assert changed_report.all_passed is False
    assert changed_report.foreground_hwnd_before == 1001
    assert changed_report.foreground_hwnd_after == 2002
    assert changed_report.foreground_hwnd_changed is True
    assert changed_report.focus_steals_observed == 1


def test_report_json_serialization_round_trip() -> None:
    report = run_zero_focus_steal_proof()
    encoded = json.dumps(report.to_dict())
    decoded = json.loads(encoded)
    assert decoded["all_passed"] is True
    assert decoded["total_cases"] == 8
    assert decoded["focus_steals_observed"] == 0
    assert len(decoded["outcomes"]) == 8
    assert all(isinstance(item["case_id"], str) for item in decoded["outcomes"])


def test_bridge_helper_wires_proof_harness() -> None:
    report = native_focus_guard_bridge.run_zero_focus_steal_proof()
    assert isinstance(report, zero_focus_steal_proof.ZeroFocusStealProofReport)
    assert report.all_passed is True
    assert report.total_cases == 8


def test_cli_main_exits_zero_and_prints_json(capsys: Any) -> None:
    rc = main([])
    assert rc == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["all_passed"] is True
    assert payload["total_cases"] == 8
