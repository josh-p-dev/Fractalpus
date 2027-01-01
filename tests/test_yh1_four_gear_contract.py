"""Behavioral tests for YH-1 4-Gear SmartScript provenance contract verifier."""

from __future__ import annotations

from fractalpus.contracts.four_gear_contract import (
    EXPECTED_GEAR_MODELS,
    FourGearContractReport,
    verify_four_gear_provenance,
    verify_four_gear_step,
)
from fractalpus.contracts.schema_contracts import verify_four_gear_contract


def _valid_four_gear_steps() -> list[dict[str, object]]:
    return [
        {
            "step_id": "s0-scan",
            "gear": "S0",
            "runner": "shell",
            "cost_usd": 0.0,
        },
        {
            "step_id": "s1-triage",
            "gear": "S1",
            "model": EXPECTED_GEAR_MODELS["S1"],
            "hosted": True,
            "request_id": "req-jev-001",
            "cost_usd": 0.0002,
        },
        {
            "step_id": "s2-plan",
            "gear": "S2",
            "model": EXPECTED_GEAR_MODELS["S2"],
            "hosted": True,
            "request_id": "req-ds-002",
            "cost_usd": 0.0014,
        },
        {
            "step_id": "s25-harness",
            "gear": "S2.5",
            "harness_id": "codex-subscription-harness",
        },
    ]


def test_valid_four_gear_provenance_passes() -> None:
    report = verify_four_gear_provenance(
        _valid_four_gear_steps(),
        workflow_id="wf-valid",
        require_multi_gear=True,
        declared_gears=["S0", "S1", "S2", "S2.5"],
    )
    assert isinstance(report, FourGearContractReport)
    assert report.ok is True
    assert report.workflow_id == "wf-valid"
    assert report.gears_seen == ("S0", "S1", "S2", "S2.5")
    assert report.step_count == 4
    assert report.violations == ()


def test_invalid_and_missing_gear_rejected() -> None:
    violations = verify_four_gear_step({"step_id": "bad", "gear": "S9"}, index=0)
    assert len(violations) == 1
    assert violations[0].code == "INVALID_GEAR"

    bad_type = verify_four_gear_step("not-a-dict", index=2)  # type: ignore[arg-type]
    assert len(bad_type) == 1
    assert bad_type[0].code == "INVALID_STEP"


def test_wrong_and_missing_model_identity_rejected() -> None:
    missing_s1 = verify_four_gear_step(
        {"step_id": "s1", "gear": "S1", "hosted": True, "cost_usd": 0.001}
    )
    assert any(v.code == "MISSING_MODEL_IDENTITY" for v in missing_s1)

    wrong_s1 = verify_four_gear_step(
        {
            "step_id": "s1",
            "gear": "S1",
            "model": "other-model-1.0",
            "hosted": True,
            "cost_usd": 0.001,
        }
    )
    assert any(v.code == "WRONG_MODEL_IDENTITY" for v in wrong_s1)

    wrong_s2 = verify_four_gear_step(
        {
            "step_id": "s2",
            "gear": "S2",
            "model": "deepseek-v3",
            "hosted": True,
            "cost_usd": 0.002,
        }
    )
    assert any(v.code == "WRONG_MODEL_IDENTITY" for v in wrong_s2)


def test_fake_zero_cost_and_shell_flattening_rejected() -> None:
    fake_zero_s1 = verify_four_gear_step(
        {
            "step_id": "s1-fake",
            "gear": "S1",
            "model": EXPECTED_GEAR_MODELS["S1"],
            "cost": "$0",
            "runner": "shell",
        }
    )
    codes = {v.code for v in fake_zero_s1}
    assert "FAKE_ZERO_COST_FLATTENING" in codes
    assert "SHELL_FLATTENED_REASONING" in codes

    fake_zero_s2 = verify_four_gear_step(
        {
            "step_id": "s2-fake",
            "gear": "S2",
            "model": EXPECTED_GEAR_MODELS["S2"],
            "cost_usd": 0,
            "hosted": True,
        }
    )
    assert any(v.code == "FAKE_ZERO_COST_FLATTENING" for v in fake_zero_s2)


def test_collapsed_multi_gear_workflow_rejected() -> None:
    only_s0 = [{"step_id": "s0-only", "gear": "S0", "runner": "bash", "cost": "$0"}]
    report = verify_four_gear_provenance(
        only_s0,
        workflow_id="wf-collapsed",
        require_multi_gear=True,
        declared_gears=["S0", "S1", "S2"],
    )
    assert report.ok is False
    assert any(v.code == "COLLAPSED_MULTI_GEAR_WORKFLOW" for v in report.violations)


def test_s25_requires_harness_provenance() -> None:
    violations = verify_four_gear_step({"step_id": "s25", "gear": "S2.5"})
    assert len(violations) == 1
    assert violations[0].code == "MISSING_HARNESS_PROVENANCE"


def test_schema_contracts_wiring_delegates_cleanly() -> None:
    ok_result = verify_four_gear_contract(
        _valid_four_gear_steps(),
        workflow_id="wf-wired",
        require_multi_gear=True,
    )
    assert ok_result["ok"] is True
    assert ok_result["workflow_id"] == "wf-wired"
    assert ok_result["violations"] == []

    bad_result = verify_four_gear_contract(
        [{"step_id": "s0-only", "gear": "S0", "runner": "shell"}],
        workflow_id="wf-wired-bad",
        require_multi_gear=True,
    )
    assert bad_result["ok"] is False
    assert bad_result["violations"][0]["code"] == "COLLAPSED_MULTI_GEAR_WORKFLOW"
