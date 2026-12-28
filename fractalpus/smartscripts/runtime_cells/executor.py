"""Guarded end-to-end SmartScript execution pipeline (`SmartScriptRuntime.run`)."""

from __future__ import annotations

import copy
import json
import logging
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Any, Mapping

from fractalpus.smartscripts._primitives import (
    _evaluate_condition,
    _utc_now_iso,
    classify_step_effect,
    compute_commit_point_index,
)
from fractalpus.smartscripts.compiler import SmartScriptManifest
from fractalpus.smartscripts.healer import _health_lock, _read_state_file
from fractalpus.smartscripts.recorder import PROVENANCE_SYNTHETIC, emit_capability_ledger_event
from fractalpus.smartscripts.runtime_cells.failure_classifier import (
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    _RUNNABLE_HEALTH_STATES,
    _dispatch_state,
    _has_live_work,
    _has_non_skipped_live_step,
    _is_trivial_noop_step,
    classify_execution_failure,
    is_half_open_probe_due,
)
from fractalpus.smartscripts.runtime_cells.receipts import SmartScriptExecutionReceipt
from fractalpus.smartscripts.runtime_cells.store import _atomic_write_json, _resolve_repo_root

logger = logging.getLogger("fractalpus.smartscripts.runtime")


def _record_live_cerebellum_trajectory(
    *,
    runtime: Any,
    manifest: SmartScriptManifest,
    effective_inputs: Mapping[str, Any],
    step_outputs: list[dict[str, Any]],
    aggregate_outputs: Mapping[str, Any],
    receipt: SmartScriptExecutionReceipt,
    provenance: str | None,
    cerebellum_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    """Best-effort recording of a verified live SmartScript run to private cerebellum JSONL."""
    try:
        from fractalpus.cul.cerebellum_daemon import LiveTrajectoryRecorder
        from fractalpus.smartscripts.native_portal_bridge import check_bucket_a_step
        from fractalpus.smartscripts.trajectory_cerebellum import (
            ActionTrajectory,
            CliAnchor,
            TrajectoryStep,
        )

        resolved_repo_root = _resolve_repo_root(runtime.store.store_dir, repo_root)
        target_dir_raw = cerebellum_dir
        if target_dir_raw is None:
            target_dir_raw = getattr(runtime, "cerebellum_dir", None)
        target_dir = (
            Path(target_dir_raw)
            if target_dir_raw is not None
            else resolved_repo_root / ".ops" / "cerebellum"
        )

        out_by_idx: dict[int, dict[str, Any]] = {}
        for item in step_outputs:
            if isinstance(item, Mapping) and isinstance(item.get("step_index"), int):
                out_by_idx[item["step_index"]] = dict(item)

        traj_steps: list[TrajectoryStep] = []
        for idx, step in enumerate(manifest.steps or ()):
            res = out_by_idx.get(step.step_index, {})
            if res.get("skipped"):
                continue
            step_kind = str(getattr(step, "step_kind", "") or "").lower()
            raw_modality = str(getattr(step, "modality", "") or "").lower()
            is_cli = raw_modality == "cli" or step_kind in {
                "shell",
                "cli",
                "command",
                "native_command",
            }
            modality = "cli" if is_cli else (raw_modality or "cli")
            raw_action = str(getattr(step, "action", "") or step_kind or "shell")
            step_action = (
                raw_action
                if raw_action in {"assert_exit", "assert_stdout", "exec"}
                else "exec"
            ) if modality == "cli" else raw_action
            params = dict(getattr(step, "params", None) or {})
            step_meta: dict[str, Any] = {
                "step_kind": step_kind,
                "smartscript_action": raw_action,
            }
            cli_anchor: CliAnchor | None = None

            if is_cli:
                raw_argv = params.get("argv") or params.get("command_argv") or params.get("command")
                if isinstance(raw_argv, (list, tuple)) and raw_argv:
                    argv = [str(a) for a in raw_argv]
                    try:
                        check_bucket_a_step(argv=argv)
                    except Exception as guard_exc:
                        step_meta["bucket_a_warning"] = str(guard_exc)
                    cli_anchor = CliAnchor(
                        argv=argv,
                        cwd_pattern=str(params.get("cwd", "") or ""),
                        expected_exit_code=0,
                    )

            traj_steps.append(
                TrajectoryStep(
                    step_index=idx,
                    modality=modality,
                    action=step_action,
                    params=params,
                    cli_anchor=cli_anchor,
                    outputs=dict(res.get("outputs") or {}) if isinstance(res.get("outputs"), Mapping) else {},
                    latency_ms=float(res.get("latency_ms", 0.0) or 0.0),
                    tokens_used=int(res.get("tokens_used", 0) or 0),
                    succeeded=bool(res.get("succeeded", True)),
                    metadata=step_meta,
                )
            )

        if not traj_steps:
            return

        trajectory = ActionTrajectory(
            trajectory_id=f"ss-{receipt.receipt_id[:12]}",
            workflow_name=str(manifest.skill_id),
            steps=traj_steps,
            inputs=dict(effective_inputs),
            outputs=dict(aggregate_outputs),
            verified=True,
            provenance=str(provenance or manifest.provenance or "live_execution"),
            source_tier=str(receipt.execution_mode),
            session_id=str(receipt.execution_id or ""),
            total_latency_ms=float(receipt.latency_ms),
            total_tokens=int(receipt.tokens_used),
            timestamp_utc=str(receipt.timestamp_utc),
            metadata={
                "skill_id": manifest.skill_id,
                "version": int(manifest.version),
                "workflow_name": str(manifest.workflow_name),
                "receipt_id": str(receipt.receipt_id),
            },
        )
        recorder = LiveTrajectoryRecorder(
            state_dir=target_dir,
            repo_root=resolved_repo_root,
        )
        recorder.record_trajectory(trajectory)
    except Exception as exc:
        logger.debug("Skipping live cerebellum trajectory recording for %s: %s", manifest.skill_id, exc)


def run_skill(
    runtime: Any,
    skill_id: str,
    inputs: dict[str, Any],
    *,
    version: int | None = None,
    auto_heal: bool = False,
    dry_run: bool = False,
    execution_id: str | None = None,
    provenance: str | None = None,
    ledger_path: Path | str | None = None,
    require_live_provenance: bool = True,
    repo_root: Path | str | None = None,
    cerebellum_dir: Path | str | None = None,
) -> SmartScriptExecutionReceipt:
    """Execute a compiled SmartScript through the full guarded pipeline."""
    t_start = time.perf_counter()
    exec_id = execution_id or uuid.uuid4().hex
    target_ledger = Path(ledger_path) if ledger_path is not None else runtime.ledger_path

    def record_invocation() -> str:
        invoke_kwargs: dict[str, Any] = {
            "capability_id": skill_id,
            "state": "invoked",
            "kind": "smartscript",
            "detail": {"version": version},
            "execution_id": exec_id,
        }
        if provenance is not None:
            invoke_kwargs["provenance"] = provenance
        invoked_ev = emit_capability_ledger_event(target_ledger, **invoke_kwargs)
        return invoked_ev["event_id"]

    def record_execution() -> str:
        event = emit_capability_ledger_event(
            target_ledger,
            capability_id=manifest.skill_id,
            state="executed",
            kind="smartscript",
            detail={"version": manifest.version},
            execution_id=exec_id,
            parent_event_id=invoked_event_id,
            provenance=effective_provenance,
        )
        return event["event_id"]

    # Distinguish planner dry_run (skip step execution) from typed skill input
    # dry_run=True (e.g. fleet/stack packs forwarding dry_run=True to preview
    # handlers). Neither may emit live ledger events, earn savings, or
    # promote skill health.
    plan_dry_run = bool(dry_run)
    raw_input_dry_run = isinstance(inputs, dict) and inputs.get("dry_run") is True
    is_dry_run = plan_dry_run or raw_input_dry_run
    is_jit = skill_id.lower().startswith("jit-")

    # 1. Load manifest & script before recording live invocation.
    try:
        manifest, manifest_path, script_path = runtime.store.load_manifest(skill_id, version)
        if manifest.skill_id != skill_id:
            raise ValueError("manifest skill_id does not match requested skill")
    except (FileNotFoundError, ValueError) as exc:
        load_invoked_id = None if is_dry_run or is_jit else record_invocation()
        return runtime._make_failure_receipt(
            skill_id=skill_id,
            version=int(version) if version is not None else 0,
            workflow_name=skill_id,
            fallback_reason="load_failed",
            t_start=t_start,
            dry_run=is_dry_run,
            error_details={"message": f"{type(exc).__name__}: {exc}"},
            execution_id=exec_id,
            parent_event_id=load_invoked_id,
            provenance=provenance,
            ledger_path=target_ledger,
        )

    # Honor schema-default dry_run=True when caller did not pass dry_run explicitly.
    if not is_dry_run and not (isinstance(inputs, dict) and "dry_run" in inputs):
        for spec in manifest.input_schema or ():
            if getattr(spec, "name", None) == "dry_run" and getattr(spec, "default", None) is True:
                is_dry_run = True
                break

    # Ordinary skills count preflight attempts. JIT requires a live step.
    invoked_event_id = None if is_dry_run or is_jit else record_invocation()

    preflight_failure = partial(
        runtime._make_failure_receipt,
        dry_run=is_dry_run,
        t_start=t_start,
        execution_id=exec_id,
        parent_event_id=invoked_event_id,
        provenance=provenance,
        ledger_path=target_ledger,
    )

    # 1b. A pinned version may run for shadow verification, but cannot
    # update the active version's health. Both status vetoes still apply.
    sdir = runtime.store.skill_dir(skill_id)

    health_target = (sdir, manifest.version if version is None else None)
    state, health = _dispatch_state(*health_target)
    if state not in _RUNNABLE_HEALTH_STATES:
        return preflight_failure(
            skill_id=skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason=f"health_{state}",
            error_details={
                "health_state": state,
                "consecutive_failures": health.get("consecutive_failures", 0),
                "last_failure_reason": health.get("last_failure_reason", ""),
            },
        )
    half_open_probe = (
        not is_dry_run
        and state == "degraded"
        and is_half_open_probe_due(health)
    )
    if half_open_probe:
        try:
            with _health_lock(sdir):
                cur_health = _read_state_file(sdir / "health.json")
                cur_health["half_open_probe"] = True
                cur_health["last_probe_utc"] = _utc_now_iso()
                _atomic_write_json(sdir / "health.json", cur_health)
        except OSError:
            pass

    # 1c. Enforce NC-RSI-2: reject PROVENANCE_SYNTHETIC for live execution
    effective_provenance = provenance or manifest.provenance
    if (require_live_provenance or is_jit) and (
        manifest.provenance == PROVENANCE_SYNTHETIC
        or provenance == PROVENANCE_SYNTHETIC
    ):
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="synthetic_provenance_rejected",
            error_details={
                "policy": "NC-RSI-2",
                "manifest_provenance": manifest.provenance,
                "run_provenance": provenance,
            },
            provenance=effective_provenance,
        )

    step_effects = [classify_step_effect(s) for s in manifest.steps]
    commit_point_index = compute_commit_point_index(manifest.steps)

    # 2. Check enabled and rollback_disabled
    if not manifest.enabled:
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="skill_disabled",
        )
    if manifest.rollback_disabled:
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="rollback_disabled",
            error_details={"rollback_reason": manifest.rollback_reason},
        )

    # 3. Verify integrity (fail closed)
    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="integrity_failed",
            error_details={"reason": integrity_reason},
        )

    # 4. Validate typed inputs & regex patterns
    valid_inputs, effective_inputs, input_err = runtime._validate_inputs(manifest, inputs)
    if not valid_inputs:
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="input_validation_failed",
            error_details={"reason": input_err},
        )

    # 5. Check preconditions
    pre_ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}}
    for cond in manifest.preconditions:
        cond_ok, cond_reason = _evaluate_condition(cond, pre_ctx)
        if not cond_ok:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="precondition_failed",
                error_details={"reason": cond_reason, "field_path": cond.field_path},
            )

    def _supports_preview_execution(m: SmartScriptManifest) -> bool:
        declares_dry_run = any(
            getattr(spec, "name", None) == "dry_run" for spec in (m.input_schema or ())
        )
        if not declares_dry_run or not m.steps:
            return False
        for st in m.steps:
            serialized = json.dumps(st.params, default=str)
            if (
                "{{dry_run}}" not in serialized
                and "{{inputs.dry_run}}" not in serialized
                and "{dry_run}" not in serialized
                and "{inputs.dry_run}" not in serialized
            ):
                return False
        return True

    if plan_dry_run or (is_dry_run and not _supports_preview_execution(manifest)):
        planned_steps: list[dict[str, Any]] = []
        for step in manifest.steps:
            context: dict[str, Any] = {
                "inputs": effective_inputs,
                "outputs": {},
                "steps": [],
            }
            if step.when is not None:
                when_ok, _ = _evaluate_condition(step.when, context)
                if not when_ok:
                    planned_steps.append(
                        {
                            "step_index": step.step_index,
                            "skipped": True,
                            "kind": step.step_kind,
                        }
                    )
                    continue
            try:
                resolved_params = runtime.render_step_params(
                    step.params,
                    effective_inputs,
                    [],
                    defer_unresolved_steps=True,
                )
            except (KeyError, IndexError) as exc:
                return preflight_failure(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="template_render_failed",
                    failed_step_index=step.step_index,
                    error_details={"message": f"{type(exc).__name__}: {exc}"},
                )
            planned_steps.append(
                {
                    "step_index": step.step_index,
                    "skipped": False,
                    "kind": step.step_kind,
                    "params": resolved_params,
                }
            )
        dry_receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex,
            timestamp_utc=_utc_now_iso(),
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="dry_run",
            hit_or_miss="dry_run",
            success=True,
            healed=False,
            healed_to_version=None,
            fallback_to_system2=False,
            fallback_reason=None,
            failed_step_index=None,
            error_details=None,
            step_outputs=[],
            outputs={"dry_run": True, "planned_steps": planned_steps},
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            tokens_used=0,
            baseline_tokens_saved=0,
            tokens_saved_est=0,
        )
        return runtime._record_receipt(
            dry_receipt, execution_id=exec_id, provenance=effective_provenance,
            ledger_path=target_ledger,
        )

    # 5b. Enforce AG-RSI-1 non-empty steps before live execution
    if not manifest.steps:
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="empty_steps_rejected",
            error_details={"policy": "AG-RSI-1", "reason": "manifest has zero steps"},
            provenance=effective_provenance,
        )

    # 6. Execute steps in order
    jit_root = _resolve_repo_root(runtime.store.store_dir, repo_root).resolve() if is_jit else None
    step_outputs: list[dict[str, Any]] = []
    aggregate_outputs: dict[str, Any] = {}
    total_tokens = 0

    for step_pos, step in enumerate(manifest.steps):
        context: dict[str, Any] = {
            "inputs": effective_inputs,
            "outputs": aggregate_outputs,
            "steps": step_outputs,
        }
        if is_jit:
            context["jit_root"] = jit_root
        if step.when is not None:
            when_ok, _ = _evaluate_condition(step.when, context)
            if not when_ok:
                step_outputs.append(
                    {
                        "step_index": step.step_index,
                        "skipped": True,
                        "outputs": {},
                        "exit_code": 0,
                        "succeeded": True,
                    }
                )
                continue

        try:
            resolved_params = runtime.render_step_params(
                step.params, effective_inputs, step_outputs
            )
        except (KeyError, IndexError) as exc:
            return preflight_failure(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="template_render_failed",
                failed_step_index=step.step_index,
                error_details={"message": f"{type(exc).__name__}: {exc}"},
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                tokens_used=total_tokens,
                provenance=effective_provenance,
            )

        rendered_step = copy.deepcopy(step)
        rendered_step.params = resolved_params
        result = runtime.execute_step(rendered_step, resolved_params, context, health_target=health_target)
        # A failed spawn consumes a retry without starting a process.
        if is_jit and not is_dry_run and invoked_event_id is None and context.get("shell_started"):
            invoked_event_id = record_invocation()
        step_outputs.append(result)
        if result.get("health_veto"):
            return preflight_failure(
                skill_id=skill_id, version=manifest.version, workflow_name=manifest.workflow_name,
                fallback_reason=result["health_veto"], failed_step_index=step.step_index,
                step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens,
            )
        total_tokens += int(result.get("tokens_used", 0))
        if isinstance(result.get("outputs"), dict):
            aggregate_outputs.update(result["outputs"])

        if not result.get("succeeded") and not step.optional:
            if is_dry_run:
                return runtime._make_failure_receipt(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    fallback_reason="step_failed",
                    t_start=t_start,
                    dry_run=True,
                    failed_step_index=step.step_index,
                    error_details={
                        "exit_code": result.get("exit_code"),
                        "error_message": result.get("error_message", ""),
                        "stderr": result.get("stderr", ""),
                        "step_effect": (
                            step_effects[step.step_index]
                            if step.step_index < len(step_effects)
                            else None
                        ),
                    },
                    step_outputs=step_outputs,
                    outputs=aggregate_outputs,
                    tokens_used=total_tokens,
                    execution_id=exec_id,
                    parent_event_id=invoked_event_id,
                    provenance=effective_provenance,
                    ledger_path=target_ledger,
                )

            failure_class = classify_execution_failure(
                exit_code=(
                    int(result["exit_code"])
                    if result.get("exit_code") is not None
                    else None
                ),
                error_message=str(result.get("error_message", "")),
                stderr=str(result.get("stderr", "")),
                stdout=str(result.get("stdout", "")),
                outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                step_kind=step.step_kind,
                skill_id=manifest.skill_id,
                failed_step_index=step.step_index,
                commit_point_index=commit_point_index,
            )

            if failure_class == FAILURE_CLASS_POST_COMMIT_NONFATAL:
                warning_msg = str(
                    (result.get("outputs") or {}).get("partial_cleanup_warning")
                    or (result.get("outputs") or {}).get("error")
                    or result.get("stderr")
                    or result.get("error_message")
                    or "post_commit_nonfatal_cleanup_warning"
                )
                logger.warning(
                    "SmartScript %s step %s encountered POST_COMMIT_NONFATAL warning: %s",
                    manifest.skill_id,
                    step.step_index,
                    warning_msg,
                )
                result["exit_code"] = 0
                result["succeeded"] = True
                result["error_message"] = ""
                if not isinstance(result.get("outputs"), dict):
                    result["outputs"] = {}
                result["outputs"]["exit_code"] = 0
                result["outputs"]["partial_cleanup_warning"] = warning_msg
                result["outputs"]["post_commit_nonfatal"] = True
                if not _is_trivial_noop_step(step, resolved_params):
                    result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
                aggregate_outputs.update(result["outputs"])
                continue

            can_auto_heal = bool(auto_heal) and version is None and not is_dry_run
            active_healer = runtime.healer
            should_invoke_healer = (
                can_auto_heal
                and (not is_jit or context.get("shell_started"))
            )
            if active_healer is None and failure_class == FAILURE_CLASS_STRUCTURAL_DRIFT and should_invoke_healer:
                from fractalpus.smartscripts.healer import SelfHealingEngine

                active_healer = SelfHealingEngine()

            if should_invoke_healer and active_healer is not None:
                from fractalpus.smartscripts.healer import StepFailureContext

                failure_ctx = StepFailureContext(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    failed_step_index=step.step_index,
                    failed_step=step,
                    resolved_params=resolved_params,
                    inputs=effective_inputs,
                    prior_step_outputs=list(step_outputs[:-1]),
                    exit_code=int(result.get("exit_code", 1)),
                    stdout=str(result.get("stdout", "")),
                    stderr=str(result.get("stderr", "")),
                    error_message=str(result.get("error_message", "")),
                    postcondition_violations=[],
                    jit_root=jit_root,
                )
                heal_result = active_healer.heal_and_resume(
                    runtime, manifest, failure_ctx, effective_inputs
                )
                total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                if getattr(heal_result, "healed", False):
                    heal_step_outputs = list(getattr(heal_result, "step_outputs", []) or [])
                    combined_outputs = heal_step_outputs if heal_step_outputs else list(step_outputs)
                    healed_ver = getattr(heal_result, "new_version", None)
                    healed_mpath_raw = getattr(heal_result, "new_manifest_path", None)
                    target_ver = int(healed_ver) if healed_ver is not None else manifest.version
                    target_mpath = Path(healed_mpath_raw) if healed_mpath_raw else manifest_path
                    if _has_live_work(combined_outputs):
                        runtime._update_health_on_success(
                            manifest.skill_id,
                            target_ver,
                            manifest=None if healed_ver is not None else manifest,
                            manifest_path=target_mpath,
                        )
                    healed_receipt = SmartScriptExecutionReceipt(
                        receipt_id=uuid.uuid4().hex,
                        timestamp_utc=_utc_now_iso(),
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        workflow_name=manifest.workflow_name,
                        execution_mode="system1_healed",
                        hit_or_miss="healed",
                        success=True,
                        healed=True,
                        healed_to_version=getattr(heal_result, "new_version", None),
                        fallback_to_system2=False,
                        fallback_reason=None,
                        failed_step_index=None,
                        error_details=None,
                        step_outputs=combined_outputs,
                        outputs=copy.deepcopy(getattr(heal_result, "outputs", {})),
                        latency_ms=(time.perf_counter() - t_start) * 1000.0,
                        tokens_used=total_tokens,
                    )
                    recorded_healed = runtime._record_receipt(
                        healed_receipt,
                        execution_id=exec_id,
                        parent_event_id=record_execution(),
                        provenance=effective_provenance,
                        ledger_path=target_ledger,
                    )
                    if not is_dry_run:
                        _record_live_cerebellum_trajectory(
                            runtime=runtime,
                            manifest=manifest,
                            effective_inputs=effective_inputs,
                            step_outputs=combined_outputs,
                            aggregate_outputs=getattr(heal_result, "outputs", {}),
                            receipt=recorded_healed,
                            provenance=effective_provenance,
                            cerebellum_dir=cerebellum_dir,
                            repo_root=repo_root,
                        )
                    return recorded_healed
                if auto_heal and runtime.healer is not None:
                    heal_reason = (
                        getattr(heal_result, "error_message", "")
                        or getattr(heal_result, "repair_reason", "")
                        or "heal_failed"
                    )
                    runtime._update_health_on_failure(
                        manifest.skill_id,
                        manifest.version,
                        str(heal_reason),
                        manifest=manifest,
                        manifest_path=manifest_path,
                        failure_class=failure_class,
                        exit_code=(
                            int(result["exit_code"])
                            if result.get("exit_code") is not None
                            else None
                        ),
                        stderr=str(result.get("stderr", "")),
                        stdout=str(result.get("stdout", "")),
                        outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                        step_kind=step.step_kind,
                        step_timeout_s=step.timeout_s,
                    )
                    return runtime._make_failure_receipt(
                        skill_id=manifest.skill_id,
                        version=manifest.version,
                        workflow_name=manifest.workflow_name,
                        fallback_reason=str(heal_reason),
                        t_start=t_start,
                        failed_step_index=step.step_index,
                        error_details={
                            "error_message": result.get("error_message", ""),
                            "heal_reason": str(heal_reason),
                            "failure_class": failure_class,
                        },
                        step_outputs=step_outputs,
                        outputs=aggregate_outputs,
                        tokens_used=total_tokens,
                        execution_id=exec_id,
                        parent_event_id=invoked_event_id,
                        provenance=effective_provenance,
                        ledger_path=target_ledger,
                    )

            health_transition, consecutive_failures, _ = runtime._update_health_on_failure(
                manifest.skill_id,
                manifest.version,
                str(result.get("error_message", "step_failed")),
                manifest=manifest,
                manifest_path=manifest_path,
                failure_class=failure_class,
                exit_code=(
                    int(result["exit_code"])
                    if result.get("exit_code") is not None
                    else None
                ),
                stderr=str(result.get("stderr", "")),
                stdout=str(result.get("stdout", "")),
                outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                step_kind=step.step_kind,
                step_timeout_s=step.timeout_s,
            )

            return runtime._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="step_failed",
                t_start=t_start,
                failed_step_index=step.step_index,
                error_details={
                    "exit_code": result.get("exit_code"),
                    "error_message": result.get("error_message", ""),
                    "stderr": result.get("stderr", ""),
                    "failure_class": failure_class,
                    "step_effect": (
                        step_effects[step.step_index]
                        if step.step_index < len(step_effects)
                        else None
                    ),
                },
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                tokens_used=total_tokens,
                execution_id=exec_id,
                parent_event_id=invoked_event_id,
                provenance=effective_provenance,
                ledger_path=target_ledger,
                deopt_payload=runtime._emit_deopt_bailout(
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    failed_step_index=step.step_index,
                    commit_point_index=commit_point_index,
                    failed_assertion=str(result.get("error_message", "step_failed")),
                    stdout_excerpt=str(result.get("stdout", "")),
                    stderr_excerpt=str(result.get("stderr", "")),
                    health_transition=health_transition,
                    consecutive_failures=consecutive_failures,
                    manifest=manifest,
                    repo_root=repo_root,
                    executed_steps=manifest.steps[: step_pos + 1],
                ),
            )

    if not _has_non_skipped_live_step(step_outputs):
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="no_live_steps_executed",
            step_outputs=step_outputs,
            outputs=aggregate_outputs,
            tokens_used=total_tokens,
            provenance=effective_provenance,
        )
    if not _has_live_work(step_outputs):
        return preflight_failure(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="trivial_noop_step_rejected",
            error_details={"policy": "AG-RSI-1"},
            step_outputs=step_outputs,
            outputs=aggregate_outputs,
            tokens_used=total_tokens,
            provenance=effective_provenance,
        )
    if is_jit and not is_dry_run and invoked_event_id is None:
        return runtime._make_failure_receipt(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="no_steps_executed",
            t_start=t_start,
            step_outputs=step_outputs,
            execution_id=exec_id,
            ledger_path=target_ledger,
        )

    executed_event_id = None if is_dry_run else record_execution()

    # 7. Check postconditions
    post_ctx: dict[str, Any] = {
        "inputs": effective_inputs,
        "outputs": aggregate_outputs,
        "steps": step_outputs,
    }
    violations: list[str] = []
    for cond in manifest.postconditions:
        cond_ok, cond_reason = _evaluate_condition(cond, post_ctx)
        if not cond_ok:
            violations.append(cond_reason)

    if violations:
        if is_dry_run:
            return runtime._make_failure_receipt(
                skill_id=manifest.skill_id,
                version=manifest.version,
                workflow_name=manifest.workflow_name,
                fallback_reason="postcondition_failed",
                t_start=t_start,
                dry_run=True,
                error_details={"violations": violations},
                step_outputs=step_outputs,
                outputs=aggregate_outputs,
                tokens_used=total_tokens,
                execution_id=exec_id,
                parent_event_id=executed_event_id or invoked_event_id,
                provenance=effective_provenance,
                ledger_path=target_ledger,
            )
        if auto_heal and version is None and runtime.healer is not None and manifest.steps:
            from fractalpus.smartscripts.healer import StepFailureContext

            last_step = manifest.steps[-1]
            failure_ctx = StepFailureContext(
                skill_id=manifest.skill_id,
                version=manifest.version,
                failed_step_index=last_step.step_index,
                failed_step=last_step,
                resolved_params=last_step.params,
                inputs=effective_inputs,
                prior_step_outputs=list(step_outputs[:-1]),
                exit_code=0,
                stdout="",
                stderr="; ".join(violations),
                error_message="postcondition_failed",
                postcondition_violations=violations,
                jit_root=jit_root,
            )
            heal_result = runtime.healer.heal_and_resume(
                runtime, manifest, failure_ctx, effective_inputs
            )
            total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
            if getattr(heal_result, "healed", False):
                healed_step_outputs = list(getattr(heal_result, "step_outputs", step_outputs))
                healed_ver = getattr(heal_result, "new_version", None)
                healed_mpath_raw = getattr(heal_result, "new_manifest_path", None)
                target_ver = int(healed_ver) if healed_ver is not None else manifest.version
                target_mpath = Path(healed_mpath_raw) if healed_mpath_raw else manifest_path
                if _has_live_work(healed_step_outputs):
                    runtime._update_health_on_success(
                        manifest.skill_id,
                        target_ver,
                        manifest=None if healed_ver is not None else manifest,
                        manifest_path=target_mpath,
                    )
                healed_receipt = SmartScriptExecutionReceipt(
                    receipt_id=uuid.uuid4().hex,
                    timestamp_utc=_utc_now_iso(),
                    skill_id=manifest.skill_id,
                    version=manifest.version,
                    workflow_name=manifest.workflow_name,
                    execution_mode="system1_healed",
                    hit_or_miss="healed",
                    success=True,
                    healed=True,
                    healed_to_version=getattr(heal_result, "new_version", None),
                    fallback_to_system2=False,
                    fallback_reason=None,
                    failed_step_index=None,
                    error_details=None,
                    step_outputs=healed_step_outputs,
                    outputs=copy.deepcopy(getattr(heal_result, "outputs", aggregate_outputs)),
                    latency_ms=(time.perf_counter() - t_start) * 1000.0,
                    tokens_used=total_tokens,
                    execution_id=exec_id,
                    parent_event_id=executed_event_id,
                    provenance=effective_provenance,
                    ledger_path=str(target_ledger),
                )
                recorded_healed = runtime._record_receipt(
                    healed_receipt,
                    execution_id=exec_id,
                    parent_event_id=executed_event_id,
                    provenance=effective_provenance,
                    ledger_path=target_ledger,
                )
                if not is_dry_run:
                    _record_live_cerebellum_trajectory(
                        runtime=runtime,
                        manifest=manifest,
                        effective_inputs=effective_inputs,
                        step_outputs=healed_step_outputs,
                        aggregate_outputs=getattr(heal_result, "outputs", aggregate_outputs),
                        receipt=recorded_healed,
                        provenance=effective_provenance,
                        cerebellum_dir=cerebellum_dir,
                        repo_root=repo_root,
                    )
                return recorded_healed

        postcond_msg = f"postcondition_failed: {'; '.join(violations)}"
        health_transition, consecutive_failures, _ = runtime._update_health_on_failure(
            manifest.skill_id,
            manifest.version,
            postcond_msg,
            manifest=manifest,
            manifest_path=manifest_path,
        )
        deopt_payload = runtime._emit_deopt_bailout(
            skill_id=manifest.skill_id,
            version=manifest.version,
            failed_step_index=manifest.steps[-1].step_index if manifest.steps else 0,
            commit_point_index=commit_point_index,
            failed_assertion=postcond_msg,
            stdout_excerpt="",
            stderr_excerpt="; ".join(violations),
            health_transition=health_transition,
            consecutive_failures=consecutive_failures,
            manifest=manifest,
            repo_root=repo_root,
            executed_steps=manifest.steps,
        )
        return runtime._make_failure_receipt(
            skill_id=manifest.skill_id,
            version=manifest.version,
            workflow_name=manifest.workflow_name,
            fallback_reason="postcondition_failed",
            t_start=t_start,
            error_details={"violations": violations},
            step_outputs=step_outputs,
            outputs=aggregate_outputs,
            tokens_used=total_tokens,
            execution_id=exec_id,
            parent_event_id=executed_event_id or invoked_event_id,
            provenance=effective_provenance,
            ledger_path=target_ledger,
            deopt_payload=deopt_payload,
        )

    # 8. Success receipt
    if not is_dry_run:
        runtime._update_health_on_success(
            manifest.skill_id,
            manifest.version,
            manifest=manifest,
            manifest_path=manifest_path,
        )
    receipt = SmartScriptExecutionReceipt(
        receipt_id=uuid.uuid4().hex,
        timestamp_utc=_utc_now_iso(),
        skill_id=manifest.skill_id,
        version=manifest.version,
        workflow_name=manifest.workflow_name,
        execution_mode="dry_run" if is_dry_run else "system1",
        hit_or_miss="dry_run" if is_dry_run else "hit",
        success=True,
        healed=False,
        healed_to_version=None,
        fallback_to_system2=False,
        fallback_reason=None,
        failed_step_index=None,
        error_details=None,
        step_outputs=step_outputs,
        outputs=aggregate_outputs,
        latency_ms=(time.perf_counter() - t_start) * 1000.0,
        tokens_used=total_tokens,
        provenance=effective_provenance,
    )
    recorded = runtime._record_receipt(
        receipt,
        execution_id=exec_id,
        parent_event_id=executed_event_id,
        provenance=effective_provenance,
        ledger_path=target_ledger,
    )
    if not is_dry_run:
        _record_live_cerebellum_trajectory(
            runtime=runtime,
            manifest=manifest,
            effective_inputs=effective_inputs,
            step_outputs=step_outputs,
            aggregate_outputs=aggregate_outputs,
            receipt=recorded,
            provenance=effective_provenance,
            cerebellum_dir=cerebellum_dir,
            repo_root=repo_root,
        )
    return recorded
