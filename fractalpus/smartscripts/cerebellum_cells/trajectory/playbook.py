"""Compiled playbooks, SHA-256 sealing, verification receipts, and compiler."""

from __future__ import annotations

import copy
import hmac
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    InputParamSpec,
    SkillCondition,
    _canonical_json,
    _evaluate_condition,
    _matches_param_type,
    _sha256_hex,
    _slugify,
    _strict_equal,
    _utc_now_iso,
)

from ._facade import _facade_attr
from .anchors import ActionTrajectory, TrajectoryStep
from .constants import (
    CEREBELLUM_SCHEMA_VERSION,
    DEFAULT_LOCAL_REPLAY_SLA_MS,
    DEFAULT_SLA_MS,
    CerebellumError,
    TierBCompilationBlockedError,
)
from .normalization import (
    TrajectoryCluster,
    _analyze_cluster_parametrization,
    is_tier_b_blocked_step,
    normalize_trajectory,
)
from .redact import _atomic_write_json
from .validation import _render_single_step, _require_exact_int

StepExecutor = Callable[[TrajectoryStep, dict[str, Any], dict[str, Any]], dict[str, Any]]


@dataclass
class PlaybookVerificationReceipt:
    playbook_id: str
    version: int
    playbook_sha256: str
    verified: bool
    dry_run: bool
    elapsed_ms: float
    under_50ms_sla: bool
    tokens_used: int
    estimated_cost_usd: float
    execution_tier: str
    steps_executed: int
    postconditions_passed: int
    postconditions_total: int
    drift_signals: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    error_message: str = ""
    timestamp_utc: str = ""
    under_40ms_sla: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "version": int(self.version),
            "playbook_sha256": str(self.playbook_sha256),
            "verified": bool(self.verified),
            "dry_run": bool(self.dry_run),
            "elapsed_ms": float(self.elapsed_ms),
            "under_50ms_sla": bool(self.under_50ms_sla),
            "under_40ms_sla": bool(self.under_40ms_sla),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "execution_tier": str(self.execution_tier),
            "steps_executed": int(self.steps_executed),
            "postconditions_passed": int(self.postconditions_passed),
            "postconditions_total": int(self.postconditions_total),
            "drift_signals": copy.deepcopy(self.drift_signals),
            "outputs": copy.deepcopy(self.outputs),
            "error_message": str(self.error_message),
            "timestamp_utc": str(self.timestamp_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PlaybookVerificationReceipt:
        if not isinstance(data, Mapping):
            raise CerebellumError("PlaybookVerificationReceipt must be a mapping")
        elapsed_ms = float(data.get("elapsed_ms", 0.0))
        raw_u40 = data.get("under_40ms_sla")
        under_40ms_sla = (elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS) if raw_u40 is None else bool(raw_u40)
        return cls(
            playbook_id=str(data["playbook_id"]),
            version=_require_exact_int(data["version"], "PlaybookVerificationReceipt.version", minimum=1),
            playbook_sha256=str(data.get("playbook_sha256", "")),
            verified=bool(data.get("verified", False)),
            dry_run=bool(data.get("dry_run", False)),
            elapsed_ms=elapsed_ms,
            under_50ms_sla=bool(data.get("under_50ms_sla", False)),
            under_40ms_sla=under_40ms_sla,
            tokens_used=_require_exact_int(data.get("tokens_used", 0), "PlaybookVerificationReceipt.tokens_used", minimum=0),
            estimated_cost_usd=float(data.get("estimated_cost_usd", 0.0)),
            execution_tier=str(data.get("execution_tier", "failed")),
            steps_executed=_require_exact_int(
                data.get("steps_executed", 0),
                "PlaybookVerificationReceipt.steps_executed",
                minimum=0,
            ),
            postconditions_passed=_require_exact_int(
                data.get("postconditions_passed", 0),
                "PlaybookVerificationReceipt.postconditions_passed",
                minimum=0,
            ),
            postconditions_total=_require_exact_int(
                data.get("postconditions_total", 0),
                "PlaybookVerificationReceipt.postconditions_total",
                minimum=0,
            ),
            drift_signals=copy.deepcopy(list(data.get("drift_signals") or [])),
            outputs=copy.deepcopy(dict(data.get("outputs") or {})),
            error_message=str(data.get("error_message", "")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
        )


@dataclass
class CompiledPlaybook:
    playbook_id: str
    workflow_name: str
    version: int = 1
    parent_version: int | None = None
    parent_sha256: str = ""
    fingerprint: str = ""
    schema_version: str = CEREBELLUM_SCHEMA_VERSION
    input_schema: list[InputParamSpec] = field(default_factory=list)
    preconditions: list[SkillCondition] = field(default_factory=list)
    steps: list[TrajectoryStep] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    source_trajectory_ids: list[str] = field(default_factory=list)
    support_count: int = 0
    provenance: str = "live_execution"
    compiled_at_utc: str = ""
    heal_history: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    playbook_sha256: str = ""

    def compute_sha256(self) -> str:
        sanitized_history: list[dict[str, Any]] = []
        for entry in self.heal_history:
            if isinstance(entry, Mapping):
                stripped = {k: copy.deepcopy(v) for k, v in entry.items() if k != "new_playbook_sha256"}
                sanitized_history.append(stripped)
            else:
                sanitized_history.append(copy.deepcopy(entry))

        content = {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "parent_version": int(self.parent_version) if self.parent_version is not None else None,
            "parent_sha256": str(self.parent_sha256),
            "fingerprint": str(self.fingerprint),
            "schema_version": str(self.schema_version),
            "input_schema": [spec.to_dict() for spec in self.input_schema],
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "steps": [step.to_dict() for step in self.steps],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "support_count": int(self.support_count),
            "provenance": str(self.provenance),
            "heal_history": sanitized_history,
        }
        if self.metadata:
            content["metadata"] = copy.deepcopy(self.metadata)
        return _sha256_hex(_canonical_json(content))

    def seal(self) -> CompiledPlaybook:
        self.playbook_sha256 = self.compute_sha256()
        return self

    def verify_seal(self) -> tuple[bool, str]:
        if not isinstance(self.playbook_sha256, str) or not self.playbook_sha256.strip():
            return False, "missing playbook_sha256 seal"
        expected = self.compute_sha256()
        if not hmac.compare_digest(self.playbook_sha256, expected):
            return False, f"playbook_sha256 mismatch: expected {expected}, got {self.playbook_sha256}"
        if self.heal_history:
            last_entry = self.heal_history[-1]
            if isinstance(last_entry, Mapping):
                stamped = last_entry.get("new_playbook_sha256")
                if isinstance(stamped, str) and stamped.strip():
                    if not hmac.compare_digest(stamped, self.playbook_sha256):
                        return (
                            False,
                            f"heal_history latest new_playbook_sha256 mismatch: "
                            f"expected {self.playbook_sha256}, got {stamped}",
                        )
        return True, "ok"

    def validate_inputs(self, inputs: Mapping[str, Any]) -> tuple[bool, dict[str, Any], str]:
        if not isinstance(inputs, Mapping):
            return False, {}, f"inputs must be a mapping, got {type(inputs).__name__}"
        validated: dict[str, Any] = {}
        declared_names = {spec.name for spec in self.input_schema}
        for spec in self.input_schema:
            if spec.name in inputs:
                val = inputs[spec.name]
                if not _matches_param_type(val, spec.param_type):
                    return (
                        False,
                        {},
                        f"input {spec.name!r} expected type {spec.param_type!r}, got {type(val).__name__}",
                    )
                if spec.allowed_values is not None and not any(
                    _strict_equal(val, allowed) for allowed in spec.allowed_values
                ):
                    return (
                        False,
                        {},
                        f"input {spec.name!r}={val!r} not in allowed_values {spec.allowed_values!r}",
                    )
                validated[spec.name] = copy.deepcopy(val)
            elif spec.required:
                return False, {}, f"missing required input {spec.name!r}"
            elif spec.default is not None:
                validated[spec.name] = copy.deepcopy(spec.default)
        for key, val in inputs.items():
            if key not in declared_names:
                validated[str(key)] = copy.deepcopy(val)
        return True, validated, ""

    def render_steps(
        self,
        inputs: Mapping[str, Any],
        step_outputs: Sequence[Mapping[str, Any]] = (),
    ) -> list[TrajectoryStep]:
        defer_missing_steps = len(step_outputs) == 0
        return [
            _render_single_step(
                step,
                inputs,
                step_outputs=step_outputs,
                defer_missing_steps=defer_missing_steps,
            )
            for step in self.steps
        ]

    def save(self, path: Path | str) -> Path:
        target = Path(path)
        return _atomic_write_json(target, self.to_dict())

    @classmethod
    def load(cls, path: Path | str) -> CompiledPlaybook:
        target = Path(path)
        raw = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "parent_version": int(self.parent_version) if self.parent_version is not None else None,
            "parent_sha256": str(self.parent_sha256),
            "fingerprint": str(self.fingerprint),
            "schema_version": str(self.schema_version),
            "input_schema": [spec.to_dict() for spec in self.input_schema],
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "steps": [step.to_dict() for step in self.steps],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "support_count": int(self.support_count),
            "provenance": str(self.provenance),
            "compiled_at_utc": str(self.compiled_at_utc),
            "heal_history": copy.deepcopy(self.heal_history),
            "metadata": copy.deepcopy(self.metadata),
            "playbook_sha256": str(self.playbook_sha256),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledPlaybook:
        if not isinstance(data, Mapping):
            raise CerebellumError("CompiledPlaybook must be a mapping")
        raw_parent_version = data.get("parent_version")
        parent_version = (
            _require_exact_int(raw_parent_version, "CompiledPlaybook.parent_version", minimum=1)
            if raw_parent_version is not None
            else None
        )
        return cls(
            playbook_id=str(data["playbook_id"]),
            workflow_name=str(data["workflow_name"]),
            version=_require_exact_int(data.get("version", 1), "CompiledPlaybook.version", minimum=1),
            parent_version=parent_version,
            parent_sha256=str(data.get("parent_sha256", "")),
            fingerprint=str(data.get("fingerprint", "")),
            schema_version=str(data.get("schema_version", CEREBELLUM_SCHEMA_VERSION)),
            input_schema=[InputParamSpec.from_dict(dict(s)) for s in (data.get("input_schema") or [])],
            preconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("preconditions") or [])],
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            postconditions=[SkillCondition.from_dict(dict(c)) for c in (data.get("postconditions") or [])],
            source_trajectory_ids=[str(t) for t in (data.get("source_trajectory_ids") or [])],
            support_count=_require_exact_int(data.get("support_count", 0), "CompiledPlaybook.support_count", minimum=0),
            provenance=str(data.get("provenance", "live_execution")),
            compiled_at_utc=str(data.get("compiled_at_utc", "")),
            heal_history=copy.deepcopy(list(data.get("heal_history") or [])),
            metadata=copy.deepcopy(dict(data.get("metadata") or {})),
            playbook_sha256=str(data.get("playbook_sha256", "")),
        )


PlaybookRegistry = Mapping[str, CompiledPlaybook] | Callable[[str, int | None], CompiledPlaybook | None]


def _build_default_conditions(
    input_schema: Sequence[InputParamSpec],
    trajectories: Sequence[ActionTrajectory],
    explicit_pre: list[SkillCondition] | None,
    explicit_post: list[SkillCondition] | None,
) -> tuple[list[SkillCondition], list[SkillCondition]]:
    if explicit_pre is not None:
        pre = [copy.deepcopy(c) for c in explicit_pre]
    else:
        pre = [
            SkillCondition(
                name=f"input_{spec.name}_exists",
                field_path=f"inputs.{spec.name}",
                operator="exists",
            )
            for spec in input_schema
            if spec.required
        ]

    if explicit_post is not None:
        post = [copy.deepcopy(c) for c in explicit_post]
    else:
        post = []
        common_output_keys: set[str] = set()
        if trajectories:
            common_output_keys = set(trajectories[0].outputs.keys())
            for traj in trajectories[1:]:
                common_output_keys &= set(traj.outputs.keys())
        for key in sorted(common_output_keys):
            post.append(
                SkillCondition(
                    name=f"output_{key}_exists",
                    field_path=f"outputs.{key}",
                    operator="exists",
                )
            )
        if not post and trajectories:
            first_step_out_keys = set(trajectories[0].steps[-1].expected_outputs.keys() or trajectories[0].steps[-1].outputs.keys())
            for key in sorted(first_step_out_keys):
                post.append(
                    SkillCondition(
                        name=f"step_output_{key}_exists",
                        field_path=f"outputs.{key}",
                        operator="exists",
                    )
                )
    return pre, post


class ProceduralCerebellumCompiler:
    """Compiles verified multi-modal action trajectories into SHA-256-sealed playbooks."""

    def __init__(
        self,
        *,
        min_support: int = 2,
        require_live_provenance: bool = True,
        max_dry_run_ms: float = DEFAULT_SLA_MS,
        enforce_tier_b_gate: bool = True,
    ) -> None:
        self.min_support = _require_exact_int(min_support, "min_support", minimum=1)
        self.require_live_provenance = bool(require_live_provenance)
        self.max_dry_run_ms = float(max_dry_run_ms)
        self.enforce_tier_b_gate = bool(enforce_tier_b_gate)

    def _validate_and_gate(self, trajectories: Sequence[ActionTrajectory]) -> list[ActionTrajectory]:
        if len(trajectories) < self.min_support:
            raise CompilationGateError(
                f"Insufficient trajectory support: got {len(trajectories)}, need >= {self.min_support}"
            )
        seen_ids: set[str] = set()
        normalized: list[ActionTrajectory] = []
        for raw_traj in trajectories:
            if raw_traj.trajectory_id in seen_ids:
                raise CompilationGateError(f"Duplicate trajectory_id detected: {raw_traj.trajectory_id!r}")
            seen_ids.add(raw_traj.trajectory_id)
            norm = normalize_trajectory(raw_traj)
            if not norm.is_verified_deterministic():
                raise CompilationGateError(
                    f"Trajectory {norm.trajectory_id!r} is not deterministically verified"
                )
            if self.require_live_provenance and norm.provenance != "live_execution":
                raise CompilationGateError(
                    f"Trajectory {norm.trajectory_id!r} has non-live provenance {norm.provenance!r}"
                )
            if self.enforce_tier_b_gate:
                for step in norm.steps:
                    blocked, reason = is_tier_b_blocked_step(step)
                    if blocked:
                        raise TierBCompilationBlockedError(
                            f"Trajectory {norm.trajectory_id!r} step {step.step_index} blocked by Tier-B gate: {reason}"
                        )
            normalized.append(norm)

        fingerprints = {
            _sha256_hex(_canonical_json([s.structural_signature() for s in t.steps]))
            for t in normalized
        }
        if len(fingerprints) != 1:
            raise CompilationGateError(
                f"Trajectories do not share a single structural fingerprint: {sorted(fingerprints)}"
            )
        return normalized

    def _run_dry_run_verification(
        self,
        playbook: CompiledPlaybook,
        sample_trajectory: ActionTrajectory,
        dry_run_executor: StepExecutor | None,
    ) -> PlaybookVerificationReceipt:
        t0 = time.perf_counter()
        seal_ok, seal_reason = playbook.verify_seal()
        if not seal_ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=True,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=0,
                estimated_cost_usd=0.0,
                execution_tier="failed",
                steps_executed=0,
                postconditions_passed=0,
                postconditions_total=len(playbook.postconditions),
                error_message=f"seal verification failed: {seal_reason}",
                timestamp_utc=_utc_now_iso(),
            )

        sample_inputs = copy.deepcopy(sample_trajectory.inputs)
        for spec in playbook.input_schema:
            if spec.name not in sample_inputs:
                if spec.param_type == "bool":
                    sample_inputs[spec.name] = False
                elif spec.param_type == "int":
                    sample_inputs[spec.name] = 0
                elif spec.param_type == "float":
                    sample_inputs[spec.name] = 0.0
                elif spec.param_type == "list":
                    sample_inputs[spec.name] = []
                elif spec.param_type == "dict":
                    sample_inputs[spec.name] = {}
                else:
                    sample_inputs[spec.name] = "sample"

        ok, valid_inputs, err = playbook.validate_inputs(sample_inputs)
        if not ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=True,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=0,
                estimated_cost_usd=0.0,
                execution_tier="failed",
                steps_executed=0,
                postconditions_passed=0,
                postconditions_total=len(playbook.postconditions),
                error_message=err,
                timestamp_utc=_utc_now_iso(),
            )

        outputs: dict[str, Any] = {}
        pre_ctx = {"inputs": valid_inputs, "outputs": outputs}
        for cond in playbook.preconditions:
            cond_ok, cond_err = _evaluate_condition(cond, pre_ctx)
            if not cond_ok:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return PlaybookVerificationReceipt(
                    playbook_id=playbook.playbook_id,
                    version=playbook.version,
                    playbook_sha256=playbook.playbook_sha256,
                    verified=False,
                    dry_run=True,
                    elapsed_ms=elapsed_ms,
                    under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                    under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                    tokens_used=0,
                    estimated_cost_usd=0.0,
                    execution_tier="failed",
                    steps_executed=0,
                    postconditions_passed=0,
                    postconditions_total=len(playbook.postconditions),
                    error_message=f"precondition {cond.name!r} failed: {cond_err}",
                    timestamp_utc=_utc_now_iso(),
                )

        drift_signals: list[dict[str, Any]] = []
        steps_executed = 0
        step_outputs_history: list[dict[str, Any]] = []

        if dry_run_executor is not None:
            from .drift_models import detect_step_drift as _default_detect_step_drift

            detect_fn = _facade_attr("detect_step_drift", _default_detect_step_drift)
            for step_idx, template_step in enumerate(playbook.steps):
                step = _render_single_step(
                    template_step,
                    valid_inputs,
                    step_outputs=step_outputs_history,
                    outputs=outputs,
                    defer_missing_steps=False,
                )
                result = dry_run_executor(step, valid_inputs, outputs)
                steps_executed += 1
                step_out: dict[str, Any] = {}
                if isinstance(result, Mapping) and isinstance(result.get("outputs"), Mapping):
                    step_out = copy.deepcopy(dict(result["outputs"]))
                    outputs.update(step_out)
                step_outputs_history.append({"outputs": step_out})
                signal = detect_fn(step, result if isinstance(result, Mapping) else {}, playbook, {"inputs": valid_inputs, "outputs": outputs})
                if signal is not None:
                    drift_signals.append(signal.to_dict())
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    return PlaybookVerificationReceipt(
                        playbook_id=playbook.playbook_id,
                        version=playbook.version,
                        playbook_sha256=playbook.playbook_sha256,
                        verified=False,
                        dry_run=True,
                        elapsed_ms=elapsed_ms,
                        under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
                        under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                        tokens_used=0,
                        estimated_cost_usd=0.0,
                        execution_tier="failed",
                        steps_executed=steps_executed,
                        postconditions_passed=0,
                        postconditions_total=len(playbook.postconditions),
                        drift_signals=drift_signals,
                        outputs=outputs,
                        error_message=signal.reason,
                        timestamp_utc=_utc_now_iso(),
                    )
        else:
            for step_idx, template_step in enumerate(playbook.steps):
                _render_single_step(
                    template_step,
                    valid_inputs,
                    step_outputs=step_outputs_history,
                    outputs=outputs,
                    defer_missing_steps=False,
                )
                steps_executed += 1
                step_out = {}
                if step_idx < len(sample_trajectory.steps):
                    orig_step = sample_trajectory.steps[step_idx]
                    if orig_step.expected_outputs:
                        step_out = copy.deepcopy(orig_step.expected_outputs)
                    elif orig_step.outputs:
                        step_out = copy.deepcopy(orig_step.outputs)
                outputs.update(copy.deepcopy(step_out))
                step_outputs_history.append({"outputs": step_out})
            outputs.update(copy.deepcopy(sample_trajectory.outputs))

        post_ctx = {"inputs": valid_inputs, "outputs": outputs}
        passed = 0
        errors: list[str] = []
        for cond in playbook.postconditions:
            cond_ok, cond_err = _evaluate_condition(cond, post_ctx)
            if cond_ok:
                passed += 1
            else:
                errors.append(f"{cond.name}: {cond_err}")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        verified = passed == len(playbook.postconditions)
        return PlaybookVerificationReceipt(
            playbook_id=playbook.playbook_id,
            version=playbook.version,
            playbook_sha256=playbook.playbook_sha256,
            verified=verified,
            dry_run=True,
            elapsed_ms=elapsed_ms,
            under_50ms_sla=elapsed_ms < self.max_dry_run_ms,
            under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
            tokens_used=0,
            estimated_cost_usd=0.0,
            execution_tier="local_deterministic_smartscript" if verified else "failed",
            steps_executed=steps_executed,
            postconditions_passed=passed,
            postconditions_total=len(playbook.postconditions),
            drift_signals=drift_signals,
            outputs=outputs,
            error_message="; ".join(errors),
            timestamp_utc=_utc_now_iso(),
        )

    def compile_cluster(
        self,
        cluster: TrajectoryCluster,
        *,
        playbook_id: str | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        dry_run_executor: StepExecutor | None = None,
    ) -> tuple[CompiledPlaybook, PlaybookVerificationReceipt]:
        normalized = self._validate_and_gate(cluster.trajectories)
        fp = _sha256_hex(_canonical_json([s.structural_signature() for s in normalized[0].steps]))
        inferred_params, _var_fields, template_steps, _invariant_count = _analyze_cluster_parametrization(normalized)
        pre, post = _build_default_conditions(inferred_params, normalized, preconditions, postconditions)
        workflow_name = cluster.workflow_name or normalized[0].workflow_name
        resolved_id = playbook_id or f"pb-{_slugify(workflow_name)}-{fp[:10]}"

        playbook = CompiledPlaybook(
            playbook_id=resolved_id,
            workflow_name=workflow_name,
            version=1,
            parent_version=None,
            parent_sha256="",
            fingerprint=fp,
            schema_version=CEREBELLUM_SCHEMA_VERSION,
            input_schema=inferred_params,
            preconditions=pre,
            steps=template_steps,
            postconditions=post,
            source_trajectory_ids=[t.trajectory_id for t in normalized],
            support_count=len(normalized),
            provenance=normalized[0].provenance,
            compiled_at_utc=_utc_now_iso(),
            heal_history=[],
        ).seal()

        receipt = self._run_dry_run_verification(playbook, normalized[0], dry_run_executor)
        return playbook, receipt

    def compile_trajectories(
        self,
        trajectories: Sequence[ActionTrajectory],
        *,
        workflow_name: str | None = None,
        playbook_id: str | None = None,
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        dry_run_executor: StepExecutor | None = None,
    ) -> tuple[CompiledPlaybook, PlaybookVerificationReceipt]:
        normalized = self._validate_and_gate(trajectories)
        fp = _sha256_hex(_canonical_json([s.structural_signature() for s in normalized[0].steps]))
        inferred_params, variable_fields, _template_steps, invariant_count = _analyze_cluster_parametrization(normalized)
        resolved_name = workflow_name or normalized[0].workflow_name
        cluster = TrajectoryCluster(
            cluster_id=f"cluster-{_slugify(resolved_name)}-{fp[:12]}",
            fingerprint=fp,
            workflow_name=resolved_name,
            trajectory_ids=[t.trajectory_id for t in normalized],
            trajectories=normalized,
            support_count=len(normalized),
            verified_count=sum(1 for t in normalized if t.is_verified_deterministic()),
            inferred_params=inferred_params,
            variable_fields=variable_fields,
            invariant_step_count=invariant_count,
        )
        return self.compile_cluster(
            cluster,
            playbook_id=playbook_id,
            preconditions=preconditions,
            postconditions=postconditions,
            dry_run_executor=dry_run_executor,
        )


__all__ = [
    "PlaybookVerificationReceipt",
    "CompiledPlaybook",
    "PlaybookRegistry",
    "_build_default_conditions",
    "ProceduralCerebellumCompiler",
]
