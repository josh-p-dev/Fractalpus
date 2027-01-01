"""Tests for DC-1 #8466 fail-closed planning gravity well enforcement."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.metacognition.gravity_well import evaluate_gravity_well_gate
from fractalpus.metacognition.intervention_bridge import (
    InterventionBridge,
    evaluate_intervention_gate,
)


def test_coupled_multi_subsystem_without_plan_blocks() -> None:
    res = evaluate_gravity_well_gate(
        {
            "target_paths": [
                "fractalpus/metacognition/gravity_well.py",
                "fractalpus/bus/launcher.py",
            ],
        }
    )
    assert res["verdict"] == "BLOCK"
    assert res["allowed"] is False
    assert res["reason_code"] == "coupled_missing_frozen_plan"
    assert res["remediation"]
    assert res["source"] == "evaluate_gravity_well_gate"


def test_coupled_multi_subsystem_with_valid_plan_allows(tmp_path: Path) -> None:
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({"epic": 8449, "issue": 8466}), encoding="utf-8")

    res = evaluate_gravity_well_gate(
        {
            "plan_path": str(plan_file),
            "subsystems": ["metacognition", "bus"],
            "coupled": True,
        }
    )
    assert res["verdict"] == "ALLOW"
    assert res["allowed"] is True
    assert res["reason_code"] == "gravity_well_clear"


def test_disjoint_single_subsystem_50_files_allows() -> None:
    targets = [f"fractalpus/metacognition/mod_{i}.py" for i in range(50)]
    res = evaluate_gravity_well_gate(
        {
            "target_paths": targets,
            "owned_globs": ["fractalpus/metacognition/*.py"],
            "disjoint": True,
        }
    )
    assert res["verdict"] == "ALLOW"
    assert res["allowed"] is True
    assert res["reason_code"] == "gravity_well_clear"


def test_corrupt_or_missing_plan_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    res_missing = evaluate_gravity_well_gate({"plan_path": str(missing)})
    assert res_missing["verdict"] == "BLOCK"
    assert res_missing["allowed"] is False
    assert res_missing["reason_code"] == "plan_artifact_unreadable"

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    res_corrupt = evaluate_gravity_well_gate({"contract_path": str(corrupt)})
    assert res_corrupt["verdict"] == "BLOCK"
    assert res_corrupt["allowed"] is False
    assert res_corrupt["reason_code"] == "plan_artifact_unreadable"

    empty = tmp_path / "empty.md"
    empty.write_text("   \n", encoding="utf-8")
    res_empty = evaluate_gravity_well_gate({"frozen_plan_path": str(empty)})
    assert res_empty["verdict"] == "BLOCK"
    assert res_empty["allowed"] is False
    assert res_empty["reason_code"] == "plan_artifact_unreadable"


def test_owned_glob_drift_blocks_by_default_and_warns_when_non_strict() -> None:
    ctx = {
        "owned_globs": ["fractalpus/metacognition/*.py"],
        "target_paths": [
            "fractalpus/metacognition/gravity_well.py",
            "fractalpus/bus/launcher.py",
        ],
    }
    res_block = evaluate_gravity_well_gate(ctx)
    assert res_block["verdict"] == "BLOCK"
    assert res_block["allowed"] is False
    assert res_block["reason_code"] == "owned_glob_drift"
    assert "fractalpus/bus/launcher.py" in res_block["drifted_paths"]

    res_warn = evaluate_gravity_well_gate({**ctx, "strict_globs": False})
    assert res_warn["verdict"] == "WARN"
    assert res_warn["allowed"] is True
    assert res_warn["reason_code"] == "owned_glob_drift"


def test_intervention_bridge_wiring_and_logging(tmp_path: Path) -> None:
    bridge = InterventionBridge(repo_root=tmp_path)
    res_block = evaluate_intervention_gate(
        {"coupling_risk": "high", "subsystems": ["a", "b"], "action_target": "bus_launch"},
        bridge=bridge,
        log_verdict=True,
    )
    assert res_block["verdict"] == "BLOCK"
    assert res_block["allowed"] is False
    assert res_block["reason_code"] == "coupled_missing_frozen_plan"
    assert res_block["remediation"]
    assert res_block["source"] == "evaluate_gravity_well_gate"

    history = bridge.load_history()
    assert len(history) == 1
    assert history[0]["decision"] == "act"
    assert history[0]["impulse_kind"] == "gravity_well_gate"
    assert history[0]["metadata"]["reason_code"] == "coupled_missing_frozen_plan"

    res_allow = evaluate_intervention_gate(
        {"target_paths": ["fractalpus/metacognition/gravity_well.py"], "sniper": True},
        bridge=bridge,
        log_verdict=False,
    )
    assert res_allow["verdict"] == "ALLOW"
    assert res_allow["allowed"] is True


def test_gate_latency_under_5ms() -> None:
    res = evaluate_gravity_well_gate(
        {
            "target_paths": [f"fractalpus/metacognition/f_{i}.py" for i in range(20)],
            "owned_globs": ["fractalpus/metacognition/*.py"],
        }
    )
    assert res["verdict"] == "ALLOW"
    assert res["latency_ms"] < 5.0
