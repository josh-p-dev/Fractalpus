"""Deterministic tests for Skill Compiler Runs 1-5 operational lifecycle (Addendum II §III)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouteRequest,
    ModalityRouter,
    ModalityTier,
)
from fractalpus.self_host_dogfood import _run_stage_modality_and_skill_compiler
from fractalpus.skill_compiler import (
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
        receipt_log_path=receipt_log,
    )

    # Run 1 — Reasoning capture
    r1 = report["run_1_reasoning_capture"]
    assert r1["verified"] is True
    assert len(r1["reasoning_steps"]) >= 3
    assert r1["modality_routing"]["modality_selected"] == "cli_api"

    # Run 2 — Variable extraction
    r2 = report["run_2_variable_extraction"]
    assert r2["verified"] is True
    assert "target_name" in r2["extracted_params"]

    # Compile — Preconditions, postconditions, SHA-256 manifest
    compiled = report["compile"]
    assert compiled["verified_run_count"] == 2
    assert len(compiled["preconditions"]) == 1
    assert len(compiled["postconditions"]) == 2
    manifest = CompiledSkillManifest.from_dict(report["manifest"])
    assert manifest.manifest_sha256 == manifest.compute_sha256()
    assert extract_parameter_names(manifest) == ["target_name"]

    # Run 3 — Fresh held-out operator on unseen 3rd target
    r3 = report["run_3_held_out_operator"]
    assert r3["success"] is True
    assert r3["execution_mode"] == "system1_compiled"
    assert r3["hit_or_miss"] == "hit"
    assert r3["fallback_to_system2"] is False

    # Run 4 — Injected invalid assumption detection & clean System-2 recovery
    r4 = report["run_4_invalid_assumption_recovery"]
    assert r4["detected"] is True
    assert r4["recovered"] is True
    assert r4["recovery_callback_count"] == 1
    assert r4["fallback_reason"]

    # Run 5 — Cross-lane reuse & measured reasoning calls eliminated
    r5 = report["run_5_cross_lane_reuse"]
    assert r5["cross_lane_hits"] == 2
    assert r5["total_compiled_hits"] == 3
    assert r5["baseline_reasoning_calls"] == 9
    assert r5["compiled_reasoning_calls"] == 0
    assert r5["reasoning_calls_eliminated"] == 9
    assert receipt_log.is_file()


def test_self_host_dogfood_stage_surfaces_r1_5_metrics(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    ops_dir = tmp_path / "ops"
    receipt = _run_stage_modality_and_skill_compiler(repo_root, ops_dir, live_mode=False)

    assert receipt.status == "ok"
    r1_5 = receipt.metrics["r1_5_lifecycle"]
    assert r1_5["extracted_params"] == ["target_name"]
    assert r1_5["run_3_held_out_hit"] is True
    assert r1_5["run_4_recovered"] is True
    assert r1_5["cross_lane_hits"] == 2
    assert r1_5["reasoning_calls_eliminated"] == 9
    assert receipt.measured_benefit["reasoning_calls_eliminated"] == 9
