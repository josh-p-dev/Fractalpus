"""Skill compiler engine, executor, and Runs 1-5 lifecycle driver."""

from __future__ import annotations

import copy
import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Sequence

from .common import (
    CompilationGateError,
    VALID_PARAM_TYPES,
    _append_jsonl,
    _canonical_json,
    _evaluate_condition,
    _infer_type_name,
    _matches_param_type,
    _parameterize_value,
    _rejection_reason,
    _render_value,
    _sha256_hex,
    _slugify,
    _strict_equal,
    _utc_now_iso,
    extract_parameter_names,
)
from .skill_models import (
    CompiledSkillManifest,
    InputParamSpec,
    SkillCondition,
    SkillExecutionReceipt,
    TrajectoryStep,
    VerificationReceipt,
    WorkflowTrajectory,
)


class SkillCompiler:
    """Compiles deterministically verified WAL trajectories into skill manifests."""

    def __init__(
        self,
        min_verified_runs: int = 2,
        require_live_provenance: bool = False,
    ) -> None:
        if type(min_verified_runs) is bool or not isinstance(min_verified_runs, int) or min_verified_runs < 2:
            raise ValueError(
                f"min_verified_runs must be an integer >= 2, got {min_verified_runs!r}"
            )
        self.min_verified_runs = min_verified_runs
        self.require_live_provenance = bool(require_live_provenance)

    def ingest_wal_jsonl(self, wal_path: Path | str) -> list[WorkflowTrajectory]:
        path = Path(wal_path)
        trajectories: list[WorkflowTrajectory] = []
        with path.open("r", encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    data = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in WAL {path} at line {line_no}: {exc}") from exc
                if not isinstance(data, dict):
                    raise ValueError(
                        f"Expected JSON object in WAL {path} at line {line_no}, got {type(data).__name__}"
                    )
                trajectories.append(WorkflowTrajectory.from_dict(data))
        return trajectories

    def compile_workflow(
        self,
        workflow_name: str,
        trajectories: Sequence[WorkflowTrajectory],
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        version: str = "1.0.0",
    ) -> CompiledSkillManifest:
        matching = [t for t in trajectories if t.workflow_name == workflow_name]
        verified: list[WorkflowTrajectory] = []
        rejected: list[str] = []
        for traj in matching:
            if (
                self.require_live_provenance
                and getattr(traj, "provenance", "live_execution") == "synthetic_test"
            ):
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} rejected trajectory {traj.trajectory_id!r}: "
                    f"synthetic_test provenance is not allowed when require_live_provenance=True"
                )
            if traj.verification.is_deterministically_verified():
                verified.append(traj)
            else:
                rejected.append(f"{traj.trajectory_id}: {_rejection_reason(traj.verification)}")

        if len(verified) < self.min_verified_runs:
            detail = "; ".join(rejected) if rejected else "no rejected runs"
            raise CompilationGateError(
                f"Workflow {workflow_name!r} failed compilation gate: "
                f"verified={len(verified)}, rejected={len(rejected)}, "
                f"required={self.min_verified_runs} ({detail})"
            )

        seen_ids: set[str] = set()
        for traj in verified:
            if traj.trajectory_id in seen_ids:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} has duplicate verified trajectory_id "
                    f"{traj.trajectory_id!r}"
                )
            seen_ids.add(traj.trajectory_id)

        self._validate_step_signatures(workflow_name, verified)
        input_schema = self._infer_input_schema(workflow_name, verified)
        compiled_steps = self._parameterize_steps(verified)

        skill_id = f"{_slugify(workflow_name)}-v{_slugify(version)}"
        manifest = CompiledSkillManifest(
            skill_id=skill_id,
            workflow_name=workflow_name,
            version=version,
            schema_version="1.0",
            input_schema=input_schema,
            preconditions=copy.deepcopy(preconditions) if preconditions else [],
            steps=compiled_steps,
            postconditions=copy.deepcopy(postconditions) if postconditions else [],
            source_trajectory_ids=[t.trajectory_id for t in verified],
            verified_run_count=len(verified),
            enabled=True,
            rollback_disabled=False,
            rollback_reason="",
            compiled_at_utc=_utc_now_iso(),
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        return manifest

    def compile_from_wal(
        self,
        wal_path: Path | str,
        version: str = "1.0.0",
    ) -> list[CompiledSkillManifest]:
        trajectories = self.ingest_wal_jsonl(wal_path)
        grouped: dict[str, list[WorkflowTrajectory]] = {}
        for traj in trajectories:
            grouped.setdefault(traj.workflow_name, []).append(traj)
        return [
            self.compile_workflow(workflow_name, grouped[workflow_name], version=version)
            for workflow_name in sorted(grouped.keys())
        ]

    @staticmethod
    def _validate_step_signatures(
        workflow_name: str,
        verified: Sequence[WorkflowTrajectory],
    ) -> None:
        base = verified[0]
        base_len = len(base.steps)
        if base_len == 0:
            raise CompilationGateError(
                f"Workflow {workflow_name!r} cannot be compiled with empty steps"
            )
        for traj in verified[1:]:
            if len(traj.steps) != base_len:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} step count mismatch: "
                    f"{base.trajectory_id} has {base_len} steps, "
                    f"{traj.trajectory_id} has {len(traj.steps)} steps"
                )
            for idx, (b_step, t_step) in enumerate(zip(base.steps, traj.steps)):
                if (
                    type(b_step.expected_exit_code) is not int
                    or type(t_step.expected_exit_code) is not int
                ):
                    raise CompilationGateError(
                        f"Workflow {workflow_name!r} step {idx} expected_exit_code must be "
                        f"an exact int (non-bool)"
                    )
                b_sig = (b_step.modality, b_step.action, b_step.expected_exit_code)
                t_sig = (t_step.modality, t_step.action, t_step.expected_exit_code)
                if b_sig != t_sig:
                    raise CompilationGateError(
                        f"Workflow {workflow_name!r} step {idx} signature mismatch between "
                        f"{base.trajectory_id} {b_sig!r} and {traj.trajectory_id} {t_sig!r}"
                    )
                b_keys = set(b_step.params.keys())
                t_keys = set(t_step.params.keys())
                if b_keys != t_keys:
                    raise CompilationGateError(
                        f"Workflow {workflow_name!r} step {idx} params key mismatch between "
                        f"{base.trajectory_id} {sorted(b_keys)!r} and "
                        f"{traj.trajectory_id} {sorted(t_keys)!r}"
                    )

    @staticmethod
    def _infer_input_schema(
        workflow_name: str,
        verified: Sequence[WorkflowTrajectory],
    ) -> list[InputParamSpec]:
        all_keys: set[str] = set()
        for traj in verified:
            all_keys.update(traj.inputs.keys())

        specs: list[InputParamSpec] = []
        total_runs = len(verified)
        for key in sorted(all_keys):
            observed_values = [t.inputs[key] for t in verified if key in t.inputs]
            required = len(observed_values) == total_runs
            observed_types: set[str] = set()
            for val in observed_values:
                inferred = _infer_type_name(val)
                if inferred is None:
                    observed_types.add(type(val).__name__)
                else:
                    observed_types.add(inferred)

            if observed_types == {"int", "float"}:
                param_type = "float"
            elif len(observed_types) == 1 and next(iter(observed_types)) in VALID_PARAM_TYPES:
                param_type = next(iter(observed_types))
            else:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} input parameter {key!r} has incompatible "
                    f"or unsupported types: {sorted(observed_types)!r}"
                )

            specs.append(
                InputParamSpec(
                    name=key,
                    param_type=param_type,
                    required=required,
                    default=None,
                    allowed_values=None,
                )
            )
        return specs

    @staticmethod
    def _parameterize_steps(verified: Sequence[WorkflowTrajectory]) -> list[TrajectoryStep]:
        base = verified[0]
        compiled_steps: list[TrajectoryStep] = []
        for idx, base_step in enumerate(base.steps):
            aligned_params = [t.steps[idx].params for t in verified]
            parameterized_params = {
                key: _parameterize_value([p[key] for p in aligned_params], verified)
                for key in sorted(base_step.params.keys())
            }
            for traj in verified:
                try:
                    rendered = _render_value(parameterized_params, traj.inputs)
                except Exception as exc:
                    raise CompilationGateError(
                        f"Workflow {base.workflow_name!r} step {idx} failed render-back "
                        f"for trajectory {traj.trajectory_id!r}: {exc}"
                    ) from exc
                if not _strict_equal(rendered, traj.steps[idx].params):
                    raise CompilationGateError(
                        f"Workflow {base.workflow_name!r} step {idx} failed strict "
                        f"render-back equivalence for trajectory {traj.trajectory_id!r}: "
                        f"rendered={rendered!r} != actual={traj.steps[idx].params!r}"
                    )
            avg_latency = sum(t.steps[idx].latency_ms for t in verified) / len(verified)
            avg_tokens = round(sum(t.steps[idx].tokens_used for t in verified) / len(verified))
            compiled_steps.append(
                TrajectoryStep(
                    step_index=base_step.step_index,
                    modality=base_step.modality,
                    action=base_step.action,
                    params=parameterized_params,
                    expected_exit_code=base_step.expected_exit_code,
                    latency_ms=avg_latency,
                    tokens_used=int(avg_tokens),
                )
            )
        return compiled_steps


StepRunner = Callable[[TrajectoryStep, dict[str, Any]], dict[str, Any]]
System2Fallback = Callable[
    [CompiledSkillManifest, dict[str, Any], str, dict[str, Any]], dict[str, Any]
]


class SkillExecutor:
    """Executes compiled System-1 skills with strict gating and System-2 fallback."""

    def __init__(
        self,
        step_runner: StepRunner,
        system2_fallback: System2Fallback | None = None,
        receipt_log_path: Path | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.step_runner = step_runner
        self.system2_fallback = system2_fallback
        self.receipt_log_path = Path(receipt_log_path) if receipt_log_path is not None else None
        self._clock = clock if clock is not None else time.perf_counter

    def execute(
        self,
        manifest: CompiledSkillManifest,
        inputs: dict[str, Any],
    ) -> SkillExecutionReceipt:
        start = self._clock()
        receipt_id = uuid.uuid4().hex
        timestamp_utc = _utc_now_iso()
        raw_inputs = copy.deepcopy(inputs) if isinstance(inputs, dict) else {}

        if manifest.rollback_disabled:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="rollback_disabled",
                error_details={
                    "reason": manifest.rollback_reason or "operator_rollback",
                    "skill_id": manifest.skill_id,
                },
                tokens_used=0,
            )

        if not manifest.enabled:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="skill_disabled",
                error_details={
                    "reason": "skill is disabled",
                    "skill_id": manifest.skill_id,
                },
                tokens_used=0,
            )

        computed_sha256 = manifest.compute_sha256()
        if not manifest.manifest_sha256 or manifest.manifest_sha256 != computed_sha256:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="runtime_error",
                error_details={
                    "stage": "manifest_integrity",
                    "expected_sha256": manifest.manifest_sha256,
                    "computed_sha256": computed_sha256,
                },
                tokens_used=0,
            )

        effective_inputs, schema_errors = self._validate_inputs(manifest, inputs)
        if schema_errors:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="schema_mismatch",
                error_details={"violations": schema_errors},
                tokens_used=0,
            )

        pre_errors = self._check_conditions(
            manifest.preconditions, {"inputs": effective_inputs, "outputs": {}}
        )
        if pre_errors:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="precondition_failed",
                error_details={"violations": pre_errors},
                tokens_used=0,
            )

        outputs: dict[str, Any] = {}
        tokens_used = 0
        for step in manifest.steps:
            if type(step.expected_exit_code) is not int:
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "expected_exit_code",
                        "expected_exit_code": step.expected_exit_code,
                    },
                    tokens_used=tokens_used,
                )

            try:
                resolved_params = _render_value(step.params, effective_inputs)
            except Exception as exc:
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "template_render",
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    },
                    tokens_used=tokens_used,
                )

            try:
                result = self.step_runner(step, resolved_params)
            except Exception as exc:
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "step_runner",
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    },
                    tokens_used=tokens_used,
                )

            if not isinstance(result, dict):
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "step_result",
                        "error_type": "TypeError",
                        "error_message": (
                            f"step_runner must return dict, got {type(result).__name__}"
                        ),
                    },
                    tokens_used=tokens_used,
                )

            step_tokens = result.get("tokens_used")
            if isinstance(step_tokens, int) and not isinstance(step_tokens, bool):
                tokens_used += step_tokens

            if "exit_code" in result:
                exit_code = result["exit_code"]
                if type(exit_code) is not int or exit_code != step.expected_exit_code:
                    return self._fallback(
                        manifest=manifest,
                        raw_inputs=raw_inputs,
                        receipt_id=receipt_id,
                        timestamp_utc=timestamp_utc,
                        start=start,
                        fallback_reason="runtime_error",
                        error_details={
                            "step_index": step.step_index,
                            "action": step.action,
                            "stage": "exit_code",
                            "expected_exit_code": step.expected_exit_code,
                            "actual_exit_code": exit_code,
                        },
                        tokens_used=tokens_used,
                    )

            outputs.update(copy.deepcopy(result))

        post_errors = self._check_conditions(
            manifest.postconditions, {"inputs": effective_inputs, "outputs": outputs}
        )
        if post_errors:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="postcondition_failed",
                error_details={"violations": post_errors},
                tokens_used=tokens_used,
            )

        receipt = SkillExecutionReceipt(
            receipt_id=receipt_id,
            timestamp_utc=timestamp_utc,
            skill_id=manifest.skill_id,
            skill_version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="system1_compiled",
            hit_or_miss="hit",
            fallback_to_system2=False,
            fallback_reason=None,
            error_details=None,
            success=True,
            outputs=outputs,
            latency_ms=max(0.0, (self._clock() - start) * 1000.0),
            tokens_used=tokens_used,
        )
        self._write_receipt(receipt)
        return receipt

    @staticmethod
    def _validate_inputs(
        manifest: CompiledSkillManifest,
        inputs: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if not isinstance(inputs, dict):
            return {}, [
                {
                    "field": "__inputs__",
                    "error": f"expected dict, got {type(inputs).__name__}",
                }
            ]

        effective = copy.deepcopy(inputs)
        errors: list[dict[str, Any]] = []
        for spec in manifest.input_schema:
            if spec.name not in effective:
                if spec.required:
                    errors.append(
                        {"field": spec.name, "error": "missing required parameter"}
                    )
                    continue
                if spec.default is not None:
                    effective[spec.name] = copy.deepcopy(spec.default)
                else:
                    continue

            value = effective[spec.name]
            if not _matches_param_type(value, spec.param_type):
                errors.append(
                    {
                        "field": spec.name,
                        "error": (
                            f"expected type {spec.param_type!r}, "
                            f"got {type(value).__name__}"
                        ),
                    }
                )
                continue

            if spec.allowed_values is not None and not any(
                _strict_equal(value, allowed) for allowed in spec.allowed_values
            ):
                errors.append(
                    {
                        "field": spec.name,
                        "error": (
                            f"value {value!r} not in allowed_values {spec.allowed_values!r}"
                        ),
                    }
                )

        return effective, errors

    @staticmethod
    def _check_conditions(
        conditions: Sequence[SkillCondition],
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        violations: list[dict[str, Any]] = []
        for cond in conditions:
            ok, reason = _evaluate_condition(cond, context)
            if not ok:
                violations.append(
                    {
                        "name": cond.name,
                        "field_path": cond.field_path,
                        "operator": cond.operator,
                        "reason": reason,
                    }
                )
        return violations

    def _fallback(
        self,
        *,
        manifest: CompiledSkillManifest,
        raw_inputs: dict[str, Any],
        receipt_id: str,
        timestamp_utc: str,
        start: float,
        fallback_reason: str,
        error_details: dict[str, Any],
        tokens_used: int,
    ) -> SkillExecutionReceipt:
        details = copy.deepcopy(error_details)
        success = False
        hit_or_miss = "miss"
        outputs: dict[str, Any] | None = None

        if self.system2_fallback is not None:
            try:
                fb_result = self.system2_fallback(
                    manifest,
                    copy.deepcopy(raw_inputs),
                    fallback_reason,
                    copy.deepcopy(details),
                )
            except Exception as exc:
                details["fallback_error"] = {
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                }
            else:
                if isinstance(fb_result, dict):
                    fb_tokens = fb_result.get("tokens_used")
                    if isinstance(fb_tokens, int) and not isinstance(fb_tokens, bool):
                        tokens_used += fb_tokens
                    if "exit_code" in fb_result and (
                        type(fb_result["exit_code"]) is not int or fb_result["exit_code"] != 0
                    ):
                        details["fallback_error"] = {
                            "error_type": "FallbackExitCodeError",
                            "error_message": (
                                f"system2_fallback returned non-zero or non-int "
                                f"exit_code {fb_result['exit_code']!r}"
                            ),
                        }
                    else:
                        success = True
                        hit_or_miss = "fallback_hit"
                        outputs = copy.deepcopy(fb_result)
                else:
                    details["fallback_error"] = {
                        "error_type": "TypeError",
                        "error_message": (
                            f"system2_fallback must return dict, got {type(fb_result).__name__}"
                        ),
                    }

        receipt = SkillExecutionReceipt(
            receipt_id=receipt_id,
            timestamp_utc=timestamp_utc,
            skill_id=manifest.skill_id,
            skill_version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="system2_fallback",
            hit_or_miss=hit_or_miss,
            fallback_to_system2=True,
            fallback_reason=fallback_reason,
            error_details=details,
            success=success,
            outputs=outputs,
            latency_ms=max(0.0, (self._clock() - start) * 1000.0),
            tokens_used=tokens_used,
        )
        self._write_receipt(receipt)
        return receipt

    def _write_receipt(self, receipt: SkillExecutionReceipt) -> None:
        if self.receipt_log_path is not None:
            _append_jsonl(self.receipt_log_path, receipt.to_dict())


def run_skill_compiler_r1_5(
    *,
    workflow_name: str,
    step_action: str,
    step_runner: StepRunner,
    modality_for_step: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    run1_target: str = "repo",
    run2_target: str = "worktree",
    heldout_target: str = "heldout_release_branch",
    lane_targets: Sequence[tuple[str, str]] = (
        ("lane_alpha", "alpha_pr_check"),
        ("lane_beta", "beta_pr_check"),
    ),
    baseline_reasoning_steps: Sequence[str] = (
        "inspect_workspace_prerequisites",
        "select_deterministic_modality_tier",
        "verify_exit_code_and_assertions",
    ),
    invalid_assumption_inputs: dict[str, Any] | None = None,
    repair_action: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    expected_failure_prefixes: tuple[str, ...] = (
        "precondition_failed",
        "schema_mismatch",
        "postcondition_failed",
        "runtime_error",
    ),
    reasoning_hook: Callable[[str, str], None] | None = None,
    manifest_out_path: Path | str | None = None,
    receipt_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute the end-to-end Runs 1-5 skill compiler lifecycle on a real workflow."""
    if run1_target == run2_target:
        raise CompilationGateError(
            f"run1_target and run2_target must be distinct, got {run1_target!r}"
        )
    if heldout_target in {run1_target, run2_target}:
        raise CompilationGateError(
            f"heldout_target {heldout_target!r} must be unseen (distinct from training targets)"
        )
    seen_lanes: set[str] = set()
    for lane_id, _lane_target in lane_targets:
        if lane_id in seen_lanes:
            raise CompilationGateError(f"duplicate lane_id {lane_id!r} in lane_targets")
        seen_lanes.add(lane_id)

    baseline_reasoning_calls = 0
    compiled_reasoning_calls = 0

    def _record_baseline_reasoning(step_name: str, target_name: str) -> None:
        nonlocal baseline_reasoning_calls
        baseline_reasoning_calls += 1
        if reasoning_hook is not None:
            reasoning_hook(step_name, target_name)

    def _evaluate_independent_checks(result: dict[str, Any]) -> tuple[bool, int, int, int | None]:
        raw_exit = result.get("exit_code")
        exit_ok = type(raw_exit) is int and raw_exit == 0
        status_ok = result.get("status") == "ok"
        assertions_passed = int(exit_ok) + int(status_ok)
        assertions_total = 2
        verified = exit_ok and status_ok
        normalized_exit = raw_exit if type(raw_exit) is int else None
        return verified, assertions_passed, assertions_total, normalized_exit

    def _capture_run(run_id: str, target_name: str) -> WorkflowTrajectory:
        params = {"target": target_name}
        for r_step in baseline_reasoning_steps:
            _record_baseline_reasoning(r_step, target_name)
        modality_decision = (
            modality_for_step(step_action, params)
            if modality_for_step is not None
            else {"modality_selected": "cli_api", "hit_or_miss": "hit", "fallback_to_system2": False}
        )
        selected_modality = str(modality_decision.get("modality_selected") or "cli_api")
        step = TrajectoryStep(
            step_index=0,
            modality=selected_modality,
            action=step_action,
            params=params,
            expected_exit_code=0,
            latency_ms=float(modality_decision.get("latency_ms", 1.0)),
            tokens_used=0,
        )
        result = step_runner(step, params)
        if not isinstance(result, dict):
            result = {}
        verified, assertions_passed, assertions_total, exit_code = _evaluate_independent_checks(result)
        payload_hash = _sha256_hex(
            _canonical_json(
                {
                    "run_id": run_id,
                    "target": target_name,
                    "action": step_action,
                    "exit_code": exit_code,
                    "verified": verified,
                }
            )
        )
        return WorkflowTrajectory(
            trajectory_id=run_id,
            workflow_name=workflow_name,
            inputs={"target_name": target_name},
            steps=[step],
            outputs={
                **result,
                "exit_code": exit_code,
                "status": result.get("status"),
                "reasoning_steps": list(baseline_reasoning_steps),
                "modality_routing": dict(modality_decision),
            },
            verification=VerificationReceipt(
                verified=verified,
                exit_code=exit_code if exit_code is not None else -1,
                assertions_passed=assertions_passed,
                assertions_total=assertions_total,
                abstained=False,
                receipt_hash=payload_hash,
            ),
            source_tier=selected_modality,
            total_latency_ms=float(modality_decision.get("latency_ms", 1.0)),
            total_tokens=0,
            timestamp_utc=_utc_now_iso(),
            provenance="live_execution",
        )

    traj_1 = _capture_run(f"{workflow_name}-r1", run1_target)
    traj_2 = _capture_run(f"{workflow_name}-r2", run2_target)

    preconditions = [
        SkillCondition(
            name="target_name_non_empty",
            field_path="inputs.target_name",
            operator="non_empty",
        ),
    ]
    postconditions = [
        SkillCondition(
            name="exit_code_zero",
            field_path="outputs.exit_code",
            operator="equals",
            expected=0,
        ),
        SkillCondition(
            name="status_ok",
            field_path="outputs.status",
            operator="equals",
            expected="ok",
        ),
    ]
    compiler = SkillCompiler(min_verified_runs=2, require_live_provenance=True)
    manifest = compiler.compile_workflow(
        workflow_name=workflow_name,
        trajectories=[traj_1, traj_2],
        preconditions=preconditions,
        postconditions=postconditions,
        version="1.0.0",
    )
    extracted_params = extract_parameter_names(manifest)
    if not extracted_params:
        raise CompilationGateError(
            f"Workflow {workflow_name!r} extracted no parameterized variables from Runs 1-2"
        )

    if manifest_out_path is not None:
        mp = Path(manifest_out_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n", encoding="utf-8")
        reloaded_manifest = CompiledSkillManifest.from_dict(json.loads(mp.read_text(encoding="utf-8")))
    else:
        reloaded_manifest = CompiledSkillManifest.from_dict(manifest.to_dict())

    heldout_operator = SkillExecutor(step_runner=step_runner, receipt_log_path=receipt_log_path)
    run3_receipt = heldout_operator.execute(reloaded_manifest, {"target_name": heldout_target})
    if run3_receipt.fallback_to_system2:
        compiled_reasoning_calls += 1

    bad_inputs = (
        dict(invalid_assumption_inputs)
        if invalid_assumption_inputs is not None
        else {"target_name": ""}
    )
    recovery_called: list[str] = []

    def _recovery_fallback(
        _manifest: CompiledSkillManifest,
        inputs: dict[str, Any],
        reason: str,
        error_details: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal compiled_reasoning_calls
        compiled_reasoning_calls += 1
        recovery_called.append(reason)
        error_type = str((error_details or {}).get("error_type") or "")
        if error_type == "RuntimeError" or not any(
            reason.startswith(prefix) for prefix in expected_failure_prefixes
        ):
            return {
                "exit_code": 1,
                "status": "error",
                "detected_reason": reason,
                "error_message": f"unexpected failure reason: {reason} ({error_type})",
            }
        repaired_inputs = (
            repair_action(inputs, reason)
            if repair_action is not None
            else {"target_name": str(inputs.get("target_name") or "").strip() or heldout_target}
        )
        repaired_target = str(repaired_inputs.get("target_name") or "").strip()
        if not repaired_target:
            return {
                "exit_code": 1,
                "status": "error",
                "detected_reason": reason,
                "error_message": "repair produced empty target_name",
            }
        repair_step = TrajectoryStep(
            step_index=0,
            modality=reloaded_manifest.steps[0].modality,
            action=step_action,
            params={"target": repaired_target},
            expected_exit_code=0,
        )
        re_exec_result = step_runner(repair_step, {"target": repaired_target})
        if not isinstance(re_exec_result, dict):
            return {"exit_code": 1, "status": "error", "detected_reason": reason}
        verified_ok, _passed, _total, re_exit = _evaluate_independent_checks(re_exec_result)
        return {
            "exit_code": 0 if verified_ok else (re_exit if re_exit is not None else 1),
            "status": "recovered" if verified_ok else "error",
            "repaired_target": repaired_target,
            "detected_reason": reason,
            "postconditions_verified": verified_ok,
        }

    recovery_operator = SkillExecutor(
        step_runner=step_runner,
        system2_fallback=_recovery_fallback,
        receipt_log_path=receipt_log_path,
    )
    run4_receipt = recovery_operator.execute(reloaded_manifest, bad_inputs)

    lane_receipts: list[dict[str, Any]] = []
    cross_lane_hits = 0
    for lane_id, lane_target in lane_targets:
        lane_executor = SkillExecutor(step_runner=step_runner, receipt_log_path=receipt_log_path)
        rcpt = lane_executor.execute(reloaded_manifest, {"target_name": lane_target})
        if rcpt.fallback_to_system2:
            compiled_reasoning_calls += 1
        is_hit = bool(rcpt.success and rcpt.execution_mode == "system1_compiled")
        if is_hit:
            cross_lane_hits += 1
        lane_receipts.append(
            {
                "lane_id": lane_id,
                "target_name": lane_target,
                "success": rcpt.success,
                "execution_mode": rcpt.execution_mode,
                "hit_or_miss": rcpt.hit_or_miss,
                "fallback_to_system2": rcpt.fallback_to_system2,
                "receipt_id": rcpt.receipt_id,
            }
        )

    total_compiled_hits = int(
        run3_receipt.success and run3_receipt.execution_mode == "system1_compiled"
    ) + cross_lane_hits
    baseline_per_training_run = baseline_reasoning_calls / 2.0
    compiled_hits_reasoning_calls = compiled_reasoning_calls - (1 if run4_receipt.fallback_to_system2 else 0)
    compiled_hits_reasoning_calls = max(0, compiled_hits_reasoning_calls)
    reasoning_calls_eliminated = max(0, baseline_reasoning_calls - compiled_reasoning_calls)

    return {
        "workflow_name": workflow_name,
        "skill_id": manifest.skill_id,
        "manifest_sha256": manifest.manifest_sha256,
        "manifest": manifest.to_dict(),
        "run_1_reasoning_capture": {
            "trajectory_id": traj_1.trajectory_id,
            "target_name": run1_target,
            "reasoning_steps": list(baseline_reasoning_steps),
            "modality_routing": traj_1.outputs.get("modality_routing", {}),
            "verified": traj_1.verification.is_deterministically_verified(),
        },
        "run_2_variable_extraction": {
            "trajectory_id": traj_2.trajectory_id,
            "target_name": run2_target,
            "extracted_params": extracted_params,
            "verified": traj_2.verification.is_deterministically_verified(),
        },
        "compile": {
            "skill_id": manifest.skill_id,
            "version": manifest.version,
            "preconditions": [c.to_dict() for c in manifest.preconditions],
            "postconditions": [c.to_dict() for c in manifest.postconditions],
            "verified_run_count": manifest.verified_run_count,
            "manifest_sha256": manifest.manifest_sha256,
        },
        "run_3_held_out_operator": {
            "target_name": heldout_target,
            "success": run3_receipt.success,
            "execution_mode": run3_receipt.execution_mode,
            "hit_or_miss": run3_receipt.hit_or_miss,
            "fallback_to_system2": run3_receipt.fallback_to_system2,
            "receipt_id": run3_receipt.receipt_id,
        },
        "run_4_invalid_assumption_recovery": {
            "injected_inputs": bad_inputs,
            "detected": bool(run4_receipt.fallback_to_system2 and run4_receipt.fallback_reason),
            "recovered": bool(
                run4_receipt.success
                and run4_receipt.hit_or_miss == "fallback_hit"
                and isinstance(run4_receipt.outputs, dict)
                and run4_receipt.outputs.get("postconditions_verified") is True
            ),
            "fallback_reason": run4_receipt.fallback_reason,
            "recovery_callback_count": len(recovery_called),
            "receipt_id": run4_receipt.receipt_id,
        },
        "run_5_cross_lane_reuse": {
            "lanes": lane_receipts,
            "cross_lane_hits": cross_lane_hits,
            "total_compiled_hits": total_compiled_hits,
            "baseline_reasoning_calls_per_run": baseline_per_training_run,
            "baseline_reasoning_calls": baseline_reasoning_calls,
            "compiled_reasoning_calls": compiled_reasoning_calls,
            "compiled_hits_reasoning_calls": compiled_hits_reasoning_calls,
            "reasoning_calls_eliminated": reasoning_calls_eliminated,
        },
    }
