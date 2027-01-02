"""Stage 3: Modality Router & WAL Workflow Skill Compiler.

Extracted from ``fractalpus.self_host_dogfood`` (SING-33C).
Zero imports from ``fractalpus.self_host_dogfood``.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.cognitive_profiler import utc_now_iso
from fractalpus.modality_router import (
    ModalityAttemptResult,
    ModalityOutcome,
    ModalityRouter,
    ModalityRouteRequest,
    ModalityTier,
)
from fractalpus.smartscripts._primitives import (
    SkillCompiler,
    SkillExecutor,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
    run_skill_compiler_r1_5,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    SYNTHETIC_WAL_FILENAME,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    atomic_write_json as _atomic_write_json,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    atomic_write_text as _atomic_write_text,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    EngineStageReceipt,
    EvidenceClass,
)


def _run_stage_modality_and_skill_compiler(repo_root: Path, ops_dir: Path, live_mode: bool) -> EngineStageReceipt:
    t0 = time.perf_counter()
    skills_dir = ops_dir / "compiled_skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    modality_receipts_path = skills_dir / "modality_receipts.jsonl"
    wal_path = skills_dir / "ops_workflows.wal.jsonl"
    synthetic_wal_path = skills_dir / SYNTHETIC_WAL_FILENAME
    exec_receipts_path = skills_dir / "skill_exec_receipts.jsonl"

    def _cli_ops_adapter(req: ModalityRouteRequest) -> ModalityAttemptResult:
        if req.action == "check_hygiene_presence":
            script_exists = (repo_root / "scripts" / "check_public_hygiene.py").is_file() or (
                (repo_root / ".ops" / "fractalpus.json").is_file() and (repo_root / "AGENTS.md").is_file()
            )
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS if script_exists else ModalityOutcome.FAILURE,
                payload={"script_exists": script_exists, "exit_code": 0 if script_exists else 1},
                reason="deterministic_fs_check" if script_exists else "hygiene_script_missing",
                latency_ms=0.5,
                cost_units=0.1,
            )
        if req.action == "check_pr_closeout_checklist":
            if (repo_root / "scripts" / "check_public_hygiene.py").is_file():
                required_checks = (
                    ("pyproject.toml", (repo_root / "pyproject.toml").is_file()),
                    ("scripts/check_public_hygiene.py", True),
                    ("tests", (repo_root / "tests").is_dir()),
                )
            else:
                required_checks = (
                    (".ops/fractalpus.json", (repo_root / ".ops" / "fractalpus.json").is_file()),
                    ("AGENTS.md", (repo_root / "AGENTS.md").is_file()),
                )
            missing = [label for label, present in required_checks if not present]
            checklist_ready = len(missing) == 0
            return ModalityAttemptResult(
                tier=ModalityTier.CLI_API,
                outcome=ModalityOutcome.SUCCESS if checklist_ready else ModalityOutcome.FAILURE,
                payload={
                    "checklist_ready": checklist_ready,
                    "missing": missing,
                    "exit_code": 0 if checklist_ready else 1,
                },
                reason="deterministic_checklist_check" if checklist_ready else "checklist_prerequisites_missing",
                latency_ms=0.3,
                cost_units=0.1,
            )
        return ModalityAttemptResult(
            tier=ModalityTier.CLI_API,
            outcome=ModalityOutcome.DECLINED,
            reason=f"unsupported_action:{req.action}",
        )

    router = ModalityRouter(
        adapters={ModalityTier.CLI_API: _cli_ops_adapter},
        receipt_log_path=modality_receipts_path,
    )
    route_receipt_1 = router.route(
        ModalityRouteRequest(task_id="dogfood_hygiene", action="check_hygiene_presence", allow_system2_fallback=False)
    )
    route_receipt_2 = router.route(
        ModalityRouteRequest(task_id="dogfood_closeout", action="check_pr_closeout_checklist", allow_system2_fallback=False)
    )

    # Scan candidate WAL files for live_execution trajectories BEFORE writing synthetic fixtures.
    candidate_wal_paths = (
        skills_dir / "live_workflows.wal.jsonl",
        ops_dir / "live_workflows.wal.jsonl",
        wal_path,
    )
    live_rows: list[dict[str, Any]] = []
    live_sha256s: list[str] = []
    live_source_paths: list[str] = []
    seen_source_paths: set[str] = set()
    for cand_path in candidate_wal_paths:
        if not cand_path.is_file():
            continue
        try:
            content = cand_path.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        cand_had_live = False
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("provenance") == "live_execution":
                verification = row.get("verification")
                if not isinstance(verification, dict):
                    continue
                if verification.get("verified") is not True:
                    continue
                if verification.get("exit_code") != 0:
                    continue
                if verification.get("abstained") is True:
                    continue
                assertions_passed = verification.get("assertions_passed")
                if not (
                    isinstance(assertions_passed, int)
                    and not isinstance(assertions_passed, bool)
                    and assertions_passed > 0
                ):
                    continue
                row_canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                live_rows.append(row)
                live_sha256s.append(hashlib.sha256(row_canonical.encode("utf-8")).hexdigest())
                cand_had_live = True
        if cand_had_live:
            path_str = str(cand_path)
            if path_str not in seen_source_paths:
                seen_source_paths.add(path_str)
                live_source_paths.append(path_str)

    def _step_runner(step: TrajectoryStep, params: dict[str, Any]) -> dict[str, Any]:
        receipt = router.route(
            ModalityRouteRequest(
                task_id=f"replay_{step.action}",
                action=step.action,
                params=params,
                allow_system2_fallback=False,
            )
        )
        payload = dict(receipt.payload or {})
        if not receipt.success:
            return {"exit_code": int(payload.get("exit_code", 1) or 1), "status": "error", **payload}
        if payload.get("exit_code", 0) != 0:
            return {"status": "error", **payload}
        if "script_exists" in payload and not payload["script_exists"]:
            return {"exit_code": 1, "status": "error", **payload}
        if "checklist_ready" in payload and not payload["checklist_ready"]:
            return {"exit_code": 1, "status": "error", **payload}
        return {"exit_code": 0, "status": "ok", **payload}

    compiler = SkillCompiler(min_verified_runs=2)
    compile_error: str | None = None
    compiled_manifests: list[Any] = []
    saved_manifest_paths: list[str] = []
    replay_receipts: list[Any] = []

    if live_rows:
        tmp_wal_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix=".live_wal_",
                suffix=".jsonl",
                dir=str(skills_dir),
                delete=False,
            ) as tmp_fh:
                tmp_wal_path = Path(tmp_fh.name)
                for row in live_rows:
                    tmp_fh.write(json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n")
            compiled_manifests = compiler.compile_from_wal(tmp_wal_path, version="1.0.0")
        except Exception as exc:  # noqa: BLE001 - report compile failure in stage receipt
            compiled_manifests = []
            compile_error = f"{exc.__class__.__name__}: {exc}"
        finally:
            if tmp_wal_path is not None:
                try:
                    tmp_wal_path.unlink()
                except OSError:
                    pass

        for manifest in compiled_manifests:
            out_path = skills_dir / f"{manifest.skill_id}.json"
            _atomic_write_json(out_path, manifest.to_dict())
            saved_manifest_paths.append(str(out_path))

        executor = SkillExecutor(step_runner=_step_runner, receipt_log_path=exec_receipts_path)
        for manifest in compiled_manifests:
            replay_inputs: dict[str, Any] = {"target_name": "dogfood_replay"}
            for row in live_rows:
                wf_name = row.get("workflow_name")
                if wf_name == manifest.workflow_name or wf_name == manifest.skill_id:
                    row_inputs = row.get("inputs")
                    if isinstance(row_inputs, dict):
                        replay_inputs = dict(row_inputs)
                    break
            replay_receipts.append(executor.execute(manifest, replay_inputs))

        replay_hits = sum(1 for r in replay_receipts if r.success and r.execution_mode == "system1_compiled")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = (
            route_receipt_1.success
            and route_receipt_2.success
            and len(compiled_manifests) >= 1
            and replay_hits == len(compiled_manifests)
            and compile_error is None
        )
        stage_evidence_class: EvidenceClass = "live_local_os_or_fs" if ok else "degraded"
        stage_live_verified = bool(live_mode and ok)
        mode_note = "" if live_mode else " (live_mode=False; live_verified suppressed)"
        err_note = f" Error: {compile_error}." if compile_error else ""
        provenance_summary = (
            f"Compiled from {len(live_rows)} live_execution WAL trajectory row(s) in "
            f"{', '.join(live_source_paths)} "
            f"(sha256={', '.join(live_sha256s)}){mode_note}.{err_note}"
        )
        stage_artifacts = [
            str(modality_receipts_path),
            *live_source_paths,
            str(exec_receipts_path),
            *saved_manifest_paths,
        ]
    else:
        # Write deterministic idempotent WAL trajectories (2 verified runs each)
        wal_trajectories = [
            WorkflowTrajectory(
                trajectory_id="wal-hygiene-001",
                workflow_name="public_hygiene_gate",
                inputs={"target_name": "repo"},
                steps=[
                    TrajectoryStep(
                        step_index=0,
                        modality="cli_api",
                        action="check_hygiene_presence",
                        params={"target": "repo"},
                        expected_exit_code=0,
                        latency_ms=1.0,
                        tokens_used=0,
                    )
                ],
                outputs={"exit_code": 0, "status": "ok"},
                verification=VerificationReceipt(
                    verified=True,
                    exit_code=0,
                    assertions_passed=2,
                    assertions_total=2,
                    abstained=False,
                    receipt_hash=hashlib.sha256(b"wal-hygiene-001").hexdigest(),
                ),
                source_tier="cli_api",
                total_latency_ms=1.0,
                total_tokens=0,
                timestamp_utc=utc_now_iso(),
            ),
            WorkflowTrajectory(
                trajectory_id="wal-hygiene-002",
                workflow_name="public_hygiene_gate",
                inputs={"target_name": "worktree"},
                steps=[
                    TrajectoryStep(
                        step_index=0,
                        modality="cli_api",
                        action="check_hygiene_presence",
                        params={"target": "worktree"},
                        expected_exit_code=0,
                        latency_ms=1.0,
                        tokens_used=0,
                    )
                ],
                outputs={"exit_code": 0, "status": "ok"},
                verification=VerificationReceipt(
                    verified=True,
                    exit_code=0,
                    assertions_passed=2,
                    assertions_total=2,
                    abstained=False,
                    receipt_hash=hashlib.sha256(b"wal-hygiene-002").hexdigest(),
                ),
                source_tier="cli_api",
                total_latency_ms=1.0,
                total_tokens=0,
                timestamp_utc=utc_now_iso(),
            ),
        ]
        wal_text = "\n".join(json.dumps(t.to_dict(), sort_keys=True) for t in wal_trajectories) + "\n"
        _atomic_write_text(synthetic_wal_path, wal_text)

        compiled_manifests = compiler.compile_from_wal(synthetic_wal_path, version="1.0.0")

        for manifest in compiled_manifests:
            out_path = skills_dir / f"{manifest.skill_id}.json"
            _atomic_write_json(out_path, manifest.to_dict())
            saved_manifest_paths.append(str(out_path))

        executor = SkillExecutor(step_runner=_step_runner, receipt_log_path=exec_receipts_path)
        replay_receipts = [executor.execute(m, {"target_name": "dogfood_replay"}) for m in compiled_manifests]
        replay_hits = sum(1 for r in replay_receipts if r.success and r.execution_mode == "system1_compiled")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = (
            route_receipt_1.success
            and route_receipt_2.success
            and len(compiled_manifests) >= 1
            and replay_hits == len(compiled_manifests)
        )
        stage_evidence_class = "synthetic_smoke"
        stage_live_verified = False
        provenance_summary = (
            "No live_execution WAL rows found; used hardcoded synthetic fixtures "
            f"(wal-hygiene-001/002) in {SYNTHETIC_WAL_FILENAME} only."
        )
        stage_artifacts = [
            str(modality_receipts_path),
            str(synthetic_wal_path),
            str(exec_receipts_path),
            *saved_manifest_paths,
        ]

    if ok:
        r1_5_manifest_path = skills_dir / "public_hygiene_gate_r1_5.manifest.json"
        r1_5_result = run_skill_compiler_r1_5(
            workflow_name="public_hygiene_gate_r1_5",
            step_action="check_hygiene_presence",
            step_runner=_step_runner,
            modality_for_step=lambda action, params: {
                "modality_selected": (
                    route_receipt_1.modality_selected
                    if action == "check_hygiene_presence"
                    else route_receipt_2.modality_selected
                )
                or "cli_api",
                "hit_or_miss": route_receipt_1.hit_or_miss,
                "fallback_to_system2": route_receipt_1.fallback_to_system2,
                "latency_ms": route_receipt_1.latency_ms,
            },
            manifest_out_path=r1_5_manifest_path,
            receipt_log_path=exec_receipts_path,
        )
        r1_5_ok = bool(
            r1_5_result["run_2_variable_extraction"]["extracted_params"]
            and r1_5_result["run_3_held_out_operator"]["success"]
            and r1_5_result["run_3_held_out_operator"]["execution_mode"] == "system1_compiled"
            and r1_5_result["run_4_invalid_assumption_recovery"]["detected"]
            and r1_5_result["run_4_invalid_assumption_recovery"]["recovered"]
            and r1_5_result["run_5_cross_lane_reuse"]["cross_lane_hits"] >= 1
        )
        r1_5_summary = {
            "ok": r1_5_ok,
            "skill_id": r1_5_result["skill_id"],
            "manifest_sha256": r1_5_result["manifest_sha256"],
            "extracted_params": r1_5_result["run_2_variable_extraction"]["extracted_params"],
            "run_3_held_out_hit": bool(
                r1_5_result["run_3_held_out_operator"]["success"]
                and r1_5_result["run_3_held_out_operator"]["execution_mode"] == "system1_compiled"
            ),
            "run_4_recovered": bool(
                r1_5_result["run_4_invalid_assumption_recovery"]["detected"]
                and r1_5_result["run_4_invalid_assumption_recovery"]["recovered"]
            ),
            "cross_lane_hits": r1_5_result["run_5_cross_lane_reuse"]["cross_lane_hits"],
            "baseline_reasoning_calls": r1_5_result["run_5_cross_lane_reuse"]["baseline_reasoning_calls"],
            "compiled_reasoning_calls": r1_5_result["run_5_cross_lane_reuse"]["compiled_reasoning_calls"],
            "reasoning_calls_eliminated": r1_5_result["run_5_cross_lane_reuse"]["reasoning_calls_eliminated"],
        }
        if not r1_5_ok:
            ok = False
            stage_evidence_class = "degraded"
            stage_live_verified = False
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
    else:
        r1_5_summary = {
            "ok": False,
            "skipped": True,
            "reason": "stage_not_ok",
            "reasoning_calls_eliminated": 0,
        }
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return EngineStageReceipt(
        engine_id="modality_router_skill_compiler",
        stage_name="Modality Router & WAL Skill Compiler",
        status="ok" if ok else "degraded",
        unit_verified=bool(ok),
        live_verified=stage_live_verified,
        latency_ms=elapsed_ms,
        metrics={
            "modality_routes_ok": int(route_receipt_1.success) + int(route_receipt_2.success),
            "compiled_skill_count": len(compiled_manifests),
            "compiled_skill_ids": [m.skill_id for m in compiled_manifests],
            "replay_hits": replay_hits,
            "replay_total": len(replay_receipts),
            "live_trajectory_count": len(live_rows),
            "live_trajectory_sha256s": live_sha256s,
            "r1_5_lifecycle": r1_5_summary,
        },
        artifacts=stage_artifacts,
        measured_benefit={
            "system1_skills_compiled": len(compiled_manifests),
            "system1_replay_hits": replay_hits,
            "modality_cli_api_hits": int(route_receipt_1.hit_or_miss == "hit") + int(route_receipt_2.hit_or_miss == "hit"),
            "reasoning_calls_eliminated": r1_5_summary["reasoning_calls_eliminated"],
        },
        modeled_benefit={
            "is_modeled": True,
            "assumptions": "Assumes 800 tokens saved per compiled System-1 replay replacing a System-2 checklist call.",
            "estimated_tokens_saved": replay_hits * 800,
        },
        error=compile_error,
        evidence_class=stage_evidence_class,
        synthetic_smoke_ok=bool(ok),
        provenance_summary=provenance_summary,
    )
