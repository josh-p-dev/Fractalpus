"""Deterministic tests for Skill Compiler Runs 1-5 operational lifecycle (Addendum II §III)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouteRequest,
    ModalityRouter,
    ModalityTier,
)
import fractalpus.self_host_dogfood as dogfood_mod
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    CompiledSkillManifest,
    TrajectoryStep,
    extract_parameter_names,
    run_skill_compiler_r1_5,
)


def _make_router() -> ModalityRouter:
    def _cli_adapter(req: ModalityRouteRequest) -> ModalityAttemptResult:
        if req.action == "check_hygiene_presence":
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS,
                payload={"exit_code": 0, "status": "ok", "target": req.params.get("target")},
                reason="deterministic_cli_check",
                latency_ms=0.4,
                cost_units=0.1,
            )
        return ModalityAttemptResult(
            tier=ModalityTier.CLI_API,
            outcome=ModalityOutcome.DECLINED,
            reason=f"unsupported:{req.action}",
        )

    return ModalityRouter(adapters={ModalityTier.CLI_API: _cli_adapter})


def test_skill_compiler_runs_1_to_5_lifecycle(tmp_path: Path) -> None:
    router = _make_router()
    receipt_log = tmp_path / "r1_5_exec_receipts.jsonl"
    manifest_path = tmp_path / "compiled.manifest.json"
    observed_reasoning: list[tuple[str, str]] = []

    def _step_runner(step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
        route = router.route(
            ModalityRouteRequest(
                task_id=f"r1_5_{step.action}",
                action=step.action,
                params=params,
                allow_system2_fallback=False,
            )
        )
        assert route.success is True
        return {"exit_code": 0, "status": "ok", **(route.payload or {})}

    report = run_skill_compiler_r1_5(
        workflow_name="public_hygiene_gate_r1_5",
        step_action="check_hygiene_presence",
        step_runner=_step_runner,
        modality_for_step=lambda action, params: {
            "modality_selected": "cli_api",
            "hit_or_miss": "hit",
            "fallback_to_system2": False,
            "latency_ms": 0.4,
        },
        reasoning_hook=lambda s, t: observed_reasoning.append((s, t)),
        manifest_out_path=manifest_path,
        receipt_log_path=receipt_log,
    )

    assert manifest_path.is_file()
    assert len(observed_reasoning) == 6  # 2 training runs * 3 reasoning steps

    r1 = report["run_1_reasoning_capture"]
    assert r1["verified"] is True
    assert r1["modality_routing"]["modality_selected"] == "cli_api"

    r2 = report["run_2_variable_extraction"]
    assert r2["verified"] is True
    assert r2["extracted_params"] == ["target_name"]

    compiled = report["compile"]
    assert compiled["verified_run_count"] == 2
    manifest = CompiledSkillManifest.from_dict(report["manifest"])
    assert manifest.manifest_sha256 == manifest.compute_sha256()
    assert extract_parameter_names(manifest) == ["target_name"]

    r3 = report["run_3_held_out_operator"]
    assert r3["success"] is True
    assert r3["execution_mode"] == "system1_compiled"
    assert r3["hit_or_miss"] == "hit"
    assert r3["fallback_to_system2"] is False

    r4 = report["run_4_invalid_assumption_recovery"]
    assert r4["detected"] is True
    assert r4["recovered"] is True
    assert r4["recovery_callback_count"] == 1

    r5 = report["run_5_cross_lane_reuse"]
    assert r5["cross_lane_hits"] == 2
    assert r5["total_compiled_hits"] == 3
    assert r5["baseline_reasoning_calls"] == 6
    assert r5["compiled_reasoning_calls"] == 1  # only Run 4 fallback
    assert r5["compiled_hits_reasoning_calls"] == 0
    assert r5["reasoning_calls_eliminated"] == 5
    assert receipt_log.is_file()


def test_negative_probes_reject_invalid_training_and_collisions() -> None:
    def _ok_runner(_step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
        return {"exit_code": 0, "status": "ok", "target": params.get("target")}

    with pytest.raises(CompilationGateError, match="must be distinct"):
        run_skill_compiler_r1_5(
            workflow_name="dup_train",
            step_action="check",
            step_runner=_ok_runner,
            run1_target="same",
            run2_target="same",
        )

    with pytest.raises(CompilationGateError, match="must be unseen"):
        run_skill_compiler_r1_5(
            workflow_name="seen_heldout",
            step_action="check",
            step_runner=_ok_runner,
            run1_target="dir_a",
            run2_target="dir_b",
            heldout_target="dir_a",
        )

    with pytest.raises(CompilationGateError, match="duplicate lane_id"):
        run_skill_compiler_r1_5(
            workflow_name="dup_lane",
            step_action="check",
            step_runner=_ok_runner,
            lane_targets=(("lane_x", "t1"), ("lane_x", "t2")),
        )

    with pytest.raises(CompilationGateError, match="failed compilation gate"):
        run_skill_compiler_r1_5(
            workflow_name="missing_exit",
            step_action="check",
            step_runner=lambda _s, _p: {"status": "ok"},
        )

    with pytest.raises(CompilationGateError, match="failed compilation gate"):
        run_skill_compiler_r1_5(
            workflow_name="zero_exit_error_status",
            step_action="check",
            step_runner=lambda _s, _p: {"exit_code": 0, "status": "error"},
        )


def test_decisive_real_worktree_dirs_and_verified_repair(tmp_path: Path) -> None:
    def _seed_dir(name: str, with_marker: bool = True) -> Path:
        d = tmp_path / name
        d.mkdir(parents=True, exist_ok=True)
        if with_marker:
            (d / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
        return d

    train_1 = _seed_dir("train_wt_1")
    train_2 = _seed_dir("train_wt_2")
    heldout = _seed_dir("heldout_wt_3")
    broken = _seed_dir("broken_wt_4", with_marker=False)
    lane_a = _seed_dir("lane_alpha_wt")
    lane_b = _seed_dir("lane_beta_wt")
    reasoning_calls: list[str] = []

    def _fs_runner(_step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
        target_path = Path(str(params["target"]))
        ok = (target_path / "AGENTS.md").is_file()
        return {"exit_code": 0 if ok else 1, "status": "ok" if ok else "missing_agents_md"}

    def _repair_missing_marker(inputs: dict[str, Any], _reason: str) -> dict[str, Any]:
        target_path = Path(str(inputs["target_name"]))
        (target_path / "AGENTS.md").write_text("# repaired\n", encoding="utf-8")
        return {"target_name": str(target_path)}

    report = run_skill_compiler_r1_5(
        workflow_name="worktree_agents_md_gate",
        step_action="check_agents_md",
        step_runner=_fs_runner,
        run1_target=str(train_1),
        run2_target=str(train_2),
        heldout_target=str(heldout),
        invalid_assumption_inputs={"target_name": str(broken)},
        repair_action=_repair_missing_marker,
        lane_targets=(("lane_alpha", str(lane_a)), ("lane_beta", str(lane_b))),
        reasoning_hook=lambda step, _t: reasoning_calls.append(step),
        manifest_out_path=tmp_path / "wt_gate.manifest.json",
    )

    assert (broken / "AGENTS.md").is_file()
    assert report["run_3_held_out_operator"]["success"] is True
    assert report["run_4_invalid_assumption_recovery"]["detected"] is True
    assert report["run_4_invalid_assumption_recovery"]["recovered"] is True
    assert report["run_5_cross_lane_reuse"]["cross_lane_hits"] == 2
    assert report["run_5_cross_lane_reuse"]["baseline_reasoning_calls"] == len(reasoning_calls) == 6
    assert report["run_5_cross_lane_reuse"]["compiled_reasoning_calls"] == 1
    assert report["run_5_cross_lane_reuse"]["reasoning_calls_eliminated"] == 5


def test_self_host_dogfood_stage_surfaces_r1_5_metrics(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ops_dir = tmp_path / "ops"
    receipt = dogfood_mod._run_stage_modality_and_skill_compiler(repo_root, ops_dir, live_mode=False)

    assert receipt.status == "ok"
    r1_5 = receipt.metrics["r1_5_lifecycle"]
    assert r1_5["ok"] is True
    assert r1_5["extracted_params"] == ["target_name"]
    assert r1_5["run_3_held_out_hit"] is True
    assert r1_5["run_4_recovered"] is True
    assert r1_5["cross_lane_hits"] == 2
    assert r1_5["baseline_reasoning_calls"] == 6
    assert r1_5["compiled_reasoning_calls"] == 1
    assert r1_5["reasoning_calls_eliminated"] == 5
    assert receipt.measured_benefit["reasoning_calls_eliminated"] == 5


def test_failed_r1_5_lifecycle_downgrades_dogfood_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_failed_r1_5(**_kwargs: Any) -> dict[str, Any]:
        return {
            "skill_id": "fake-skill",
            "manifest_sha256": "0" * 64,
            "run_2_variable_extraction": {"extracted_params": []},
            "run_3_held_out_operator": {"success": False, "execution_mode": "system2_fallback"},
            "run_4_invalid_assumption_recovery": {"detected": True, "recovered": False},
            "run_5_cross_lane_reuse": {
                "cross_lane_hits": 0,
                "baseline_reasoning_calls": 6,
                "compiled_reasoning_calls": 3,
                "reasoning_calls_eliminated": 3,
            },
        }

    monkeypatch.setattr(dogfood_mod, "run_skill_compiler_r1_5", _fake_failed_r1_5)
    repo_root = Path(__file__).resolve().parent.parent
    receipt = dogfood_mod._run_stage_modality_and_skill_compiler(repo_root, tmp_path / "ops", live_mode=False)
    assert receipt.status == "degraded"
    assert receipt.live_verified is False
    assert receipt.metrics["r1_5_lifecycle"]["ok"] is False
