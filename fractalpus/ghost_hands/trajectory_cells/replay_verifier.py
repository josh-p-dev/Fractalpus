"""Replay verification cell for compiled SmartScript v2 DAG packs.

Validates packs with ``DagPlan.from_dict``, enforces Tier B hard-wall pauses,
executes bounded synthesized loops, dispatches hosted-Jev drift fallbacks on
selector/UI drift, and emits deterministic ``ReplayParityReceipt`` summaries.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fractalpus.ghost_hands.trajectory_cells.base import (
    CellContext,
    TrajectoryCell,
    register_trajectory_cell,
)
from fractalpus.ghost_hands.trajectory_cells.jev_fallback_hook import (
    FallbackTelemetryReceipt,
    dispatch_jev_fallback,
)
from fractalpus.smartscripts.dag import DagPlan, canonical_hash

_TEMPLATE_TOKEN_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")


def _render_template(value: Any, resolved_inputs: Mapping[str, Any]) -> Any:
    if not isinstance(value, str):
        return value

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in resolved_inputs and resolved_inputs[key] is not None:
            return str(resolved_inputs[key])
        return match.group(0)

    return _TEMPLATE_TOKEN_RE.sub(_replace, value)


def _condition_satisfied(condition: Mapping[str, Any], result: Mapping[str, Any]) -> bool:
    if not condition:
        return True
    merged: dict[str, Any] = {}
    for bucket in ("outputs", "verified_delta", "post_state"):
        val = result.get(bucket)
        if isinstance(val, Mapping):
            merged.update(val)
    return all(merged.get(k) == v for k, v in condition.items())


def _has_verified_post_state(step: Mapping[str, Any]) -> bool:
    if step.get("requires_post_state_verification"):
        return False
    expected = step.get("expected_post_state")
    if isinstance(expected, Mapping) and expected and not expected.get("unverified_post_state"):
        return True
    verified_delta = step.get("verified_delta")
    if (
        isinstance(verified_delta, Mapping)
        and verified_delta
        and not verified_delta.get("unverified_post_state")
    ):
        return True
    receipt = step.get("verification_receipt")
    return bool(
        (isinstance(receipt, Mapping) and receipt) or step.get("post_state_verified") is True
    )


def _post_state_matches(expected: Any, result: Mapping[str, Any]) -> bool:
    if not isinstance(expected, Mapping) or not expected or expected.get("unverified_post_state"):
        return False
    actual = result.get("post_state") or result.get("verified_delta") or {}
    if not isinstance(actual, Mapping):
        return False
    return all(actual.get(k) == v for k, v in expected.items())


@dataclass
class ReplayStepReceipt:
    """Per-step execution receipt from ``verify_compiled_pack``."""

    node_id: str
    index: int
    action: str
    mode: str
    ok: bool
    cost_usd: float = 0.0
    loop_iterations: int = 1
    selector_used: str = ""
    regrounded: bool = False
    post_state_matched: bool = True
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "index": int(self.index),
            "action": self.action,
            "mode": self.mode,
            "ok": bool(self.ok),
            "cost_usd": float(self.cost_usd),
            "loop_iterations": int(self.loop_iterations),
            "selector_used": self.selector_used,
            "regrounded": bool(self.regrounded),
            "post_state_matched": bool(self.post_state_matched),
            "error": self.error,
        }


@dataclass
class ReplayParityReceipt:
    """Aggregate verification receipt returned by ``verify_compiled_pack``."""

    status: str
    parity_passed: bool
    matched_steps: int
    total_steps: int
    deterministic_steps: int
    jev_fallback_steps: int
    deterministic_cost_usd: float = 0.0
    jev_fallback_cost_usd: float = 0.0
    total_cost_usd: float = 0.0
    loop_iterations_executed: int = 0
    drift_recoveries: int = 0
    provenance_sha256: str = ""
    paused_step_id: str = ""
    hard_wall_id: str = ""
    failed_step_id: str = ""
    mismatches: dict[str, Any] = field(default_factory=dict)
    step_receipts: list[dict[str, Any]] = field(default_factory=list)
    fallback_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "parity_passed": bool(self.parity_passed),
            "matched_steps": int(self.matched_steps),
            "total_steps": int(self.total_steps),
            "deterministic_steps": int(self.deterministic_steps),
            "jev_fallback_steps": int(self.jev_fallback_steps),
            "deterministic_cost_usd": float(self.deterministic_cost_usd),
            "jev_fallback_cost_usd": float(self.jev_fallback_cost_usd),
            "total_cost_usd": float(self.total_cost_usd),
            "loop_iterations_executed": int(self.loop_iterations_executed),
            "drift_recoveries": int(self.drift_recoveries),
            "provenance_sha256": self.provenance_sha256,
            "paused_step_id": self.paused_step_id,
            "hard_wall_id": self.hard_wall_id,
            "failed_step_id": self.failed_step_id,
            "mismatches": dict(self.mismatches),
            "step_receipts": list(self.step_receipts),
            "fallback_receipts": list(self.fallback_receipts),
        }


def _resolve_inputs(pack: Mapping[str, Any], inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    resolved: dict[str, Any] = {}
    for section_key in ("inputs", "parameters"):
        section = pack.get(section_key)
        if isinstance(section, Mapping):
            for name, spec in section.items():
                if isinstance(spec, Mapping) and not spec.get("secret", False):
                    if "default" in spec and spec["default"] is not None:
                        resolved[name] = spec["default"]
                elif not isinstance(spec, Mapping):
                    resolved[name] = spec
    if inputs:
        resolved.update(dict(inputs))
    return resolved


def _default_executor(step_spec: dict[str, Any], _inputs: dict[str, Any]) -> dict[str, Any]:
    expected = step_spec.get("expected_post_state")
    post_state = copy.deepcopy(dict(expected)) if isinstance(expected, Mapping) else {}
    return {
        "ok": True,
        "cost_usd": 0.0,
        "post_state": post_state,
        "verified_delta": post_state,
        "outputs": {},
    }


def verify_compiled_pack(
    pack: Mapping[str, Any],
    *,
    trajectory: Any = None,
    inputs: Mapping[str, Any] | None = None,
    executor: Callable[[dict[str, Any], dict[str, Any]], Mapping[str, Any]] | None = None,
    jev_fallback_fn: Callable[..., Any] | None = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    approved_steps: Iterable[str | int] | None = None,
) -> ReplayParityReceipt:
    """Validate and replay a compiled ``smartscript.v2`` pack, returning a parity receipt."""
    plan = DagPlan.from_dict(dict(pack))
    run_step = executor or _default_executor
    resolved_inputs = _resolve_inputs(pack, inputs)
    approved_set = {str(item) for item in (approved_steps or ())}
    fallback_hooks = pack.get("fallback_hooks") if isinstance(pack.get("fallback_hooks"), Mapping) else {}

    node_map: dict[str, dict[str, Any]] = {}
    for node in plan.nodes:
        node_map[node.id] = copy.deepcopy(node.to_dict())

    topo_order = list(plan.topo_order)
    total_steps = len(topo_order)
    matched_steps = 0
    deterministic_steps = 0
    jev_fallback_steps = 0
    deterministic_cost_usd = 0.0
    jev_fallback_cost_usd = 0.0
    loop_iterations_executed = 0
    drift_recoveries = 0
    mismatches: dict[str, Any] = {}
    step_receipts: list[dict[str, Any]] = []
    fallback_receipts: list[dict[str, Any]] = []
    last_result: Mapping[str, Any] = {}

    for idx, node_id in enumerate(topo_order):
        node_dict = node_map.get(node_id, {})
        raw_spec = node_dict.get("spec") if isinstance(node_dict.get("spec"), Mapping) else {}
        raw_params = node_dict.get("params") if isinstance(node_dict.get("params"), Mapping) else {}
        step_spec = copy.deepcopy(dict(raw_params))
        step_spec.update(copy.deepcopy(dict(raw_spec)))
        step_spec.setdefault("node_id", node_id)
        step_spec.setdefault("index", idx)
        action = str(step_spec.get("action") or node_dict.get("kind") or "det")
        step_spec["action"] = action

        if "url_template" in step_spec:
            step_spec["url"] = _render_template(step_spec["url_template"], resolved_inputs)
        if "value_template" in step_spec:
            step_spec["value"] = _render_template(step_spec["value_template"], resolved_inputs)

        # Tier B hard-wall pause check
        if step_spec.get("requires_tier_b_pause") and (
            node_id not in approved_set and str(idx) not in approved_set
        ):
            receipt = ReplayStepReceipt(
                node_id=node_id,
                index=idx,
                action=action,
                mode="paused_tier_b",
                ok=False,
                selector_used=str(step_spec.get("selector") or ""),
                post_state_matched=False,
            )
            step_receipts.append(receipt.to_dict())
            total_cost = round(deterministic_cost_usd + jev_fallback_cost_usd, 10)
            return ReplayParityReceipt(
                status="paused_tier_b",
                parity_passed=False,
                matched_steps=matched_steps,
                total_steps=total_steps,
                deterministic_steps=deterministic_steps,
                jev_fallback_steps=jev_fallback_steps,
                deterministic_cost_usd=deterministic_cost_usd,
                jev_fallback_cost_usd=jev_fallback_cost_usd,
                total_cost_usd=total_cost,
                loop_iterations_executed=loop_iterations_executed,
                drift_recoveries=drift_recoveries,
                provenance_sha256=canonical_hash(
                    {"plan_id": plan.plan_id, "step_receipts": step_receipts}
                ),
                paused_step_id=node_id,
                hard_wall_id=str(step_spec.get("hard_wall_id") or ""),
                mismatches=mismatches,
                step_receipts=step_receipts,
                fallback_receipts=fallback_receipts,
            )

        # Loop execution
        loop_pred = step_spec.get("loop_predicate")
        loop_iters = 0
        if isinstance(loop_pred, Mapping):
            mode = str(loop_pred.get("mode") or "until")
            condition = loop_pred.get("condition") if isinstance(loop_pred.get("condition"), Mapping) else {}
            max_iters = max(1, int(loop_pred.get("max_iterations", 1)))
            converged = False
            result: Mapping[str, Any] = {}
            for _ in range(max_iters):
                loop_iters += 1
                loop_iterations_executed += 1
                result = run_step(step_spec, resolved_inputs)
                sat = _condition_satisfied(condition, result)
                if (mode == "until" and sat) or (mode == "while" and not sat):
                    converged = True
                    break
            if not converged:
                receipt = ReplayStepReceipt(
                    node_id=node_id,
                    index=idx,
                    action=action,
                    mode="failed",
                    ok=False,
                    loop_iterations=loop_iters,
                    selector_used=str(step_spec.get("selector") or ""),
                    post_state_matched=False,
                    error="loop_bound_exceeded",
                )
                step_receipts.append(receipt.to_dict())
                total_cost = round(deterministic_cost_usd + jev_fallback_cost_usd, 10)
                return ReplayParityReceipt(
                    status="loop_bound_exceeded",
                    parity_passed=False,
                    matched_steps=matched_steps,
                    total_steps=total_steps,
                    deterministic_steps=deterministic_steps,
                    jev_fallback_steps=jev_fallback_steps,
                    deterministic_cost_usd=deterministic_cost_usd,
                    jev_fallback_cost_usd=jev_fallback_cost_usd,
                    total_cost_usd=total_cost,
                    loop_iterations_executed=loop_iterations_executed,
                    drift_recoveries=drift_recoveries,
                    provenance_sha256=canonical_hash(
                        {"plan_id": plan.plan_id, "step_receipts": step_receipts}
                    ),
                    failed_step_id=node_id,
                    mismatches=mismatches,
                    step_receipts=step_receipts,
                    fallback_receipts=fallback_receipts,
                )
        else:
            loop_iters = 1
            result = run_step(step_spec, resolved_inputs)

        step_mode = "deterministic"
        step_cost = float(result.get("cost_usd") or 0.0)
        regrounded = False
        has_hook = node_id in fallback_hooks or bool(step_spec.get("fallback_hook"))
        drift_detected = bool(
            result.get("drift_detected")
            or result.get("error_kind") == "selector_drift"
            or (result.get("ok") is False and has_hook and (jev_fallback_fn or ask_pack_fn))
        )

        if drift_detected and (jev_fallback_fn or ask_pack_fn):
            step_mode = "jev_fallback"
            jev_fallback_steps += 1
            if jev_fallback_fn is not None:
                fb_out = jev_fallback_fn(step_spec, result)
                if isinstance(fb_out, tuple) and len(fb_out) == 2:
                    updated_step, fb_receipt = fb_out
                else:
                    updated_step, fb_receipt = step_spec, fb_out
            else:
                updated_step, fb_receipt = dispatch_jev_fallback(
                    step_spec,
                    drift_kind=str(result.get("error_kind") or "selector_drift"),
                    drift_reason=str(result.get("error") or "selector_not_found"),
                    payload={"result": dict(result)},
                    ask_pack_fn=ask_pack_fn,
                )

            if isinstance(fb_receipt, FallbackTelemetryReceipt):
                fb_dict = fb_receipt.to_dict()
            elif isinstance(fb_receipt, Mapping):
                fb_dict = dict(fb_receipt)
            else:
                fb_dict = {}

            fallback_receipts.append(fb_dict)
            fb_cost = float(fb_dict.get("cost_usd") or 0.0)
            jev_fallback_cost_usd += fb_cost
            step_cost += fb_cost

            if fb_dict.get("recovered"):
                drift_recoveries += 1
                regrounded = True
                if isinstance(updated_step, Mapping):
                    step_spec = copy.deepcopy(dict(updated_step))
                result = run_step(step_spec, resolved_inputs)
            else:
                receipt = ReplayStepReceipt(
                    node_id=node_id,
                    index=idx,
                    action=action,
                    mode="failed",
                    ok=False,
                    cost_usd=step_cost,
                    loop_iterations=loop_iters,
                    selector_used=str(step_spec.get("selector") or ""),
                    regrounded=False,
                    post_state_matched=False,
                    error=str(result.get("error") or "drift_recovery_failed"),
                )
                step_receipts.append(receipt.to_dict())
                total_cost = round(deterministic_cost_usd + jev_fallback_cost_usd, 10)
                return ReplayParityReceipt(
                    status="drift_failed",
                    parity_passed=False,
                    matched_steps=matched_steps,
                    total_steps=total_steps,
                    deterministic_steps=deterministic_steps,
                    jev_fallback_steps=jev_fallback_steps,
                    deterministic_cost_usd=deterministic_cost_usd,
                    jev_fallback_cost_usd=jev_fallback_cost_usd,
                    total_cost_usd=total_cost,
                    loop_iterations_executed=loop_iterations_executed,
                    drift_recoveries=drift_recoveries,
                    provenance_sha256=canonical_hash(
                        {"plan_id": plan.plan_id, "step_receipts": step_receipts}
                    ),
                    failed_step_id=node_id,
                    mismatches=mismatches,
                    step_receipts=step_receipts,
                    fallback_receipts=fallback_receipts,
                )
        else:
            deterministic_steps += 1
            deterministic_cost_usd += step_cost

        last_result = result
        expected_post_state = step_spec.get("expected_post_state")
        if step_spec.get("requires_post_state_verification") or not (
            isinstance(expected_post_state, Mapping) and expected_post_state
        ):
            matched = False
            mismatches[node_id] = {
                "expected": expected_post_state,
                "actual": result.get("post_state") or result.get("verified_delta"),
                "reason": "missing_expected_post_state",
            }
        else:
            matched = _post_state_matches(expected_post_state, result)
            if matched and result.get("ok", True):
                matched_steps += 1
            elif not matched:
                mismatches[node_id] = {
                    "expected": expected_post_state,
                    "actual": result.get("post_state") or result.get("verified_delta"),
                }

        step_receipts.append(
            ReplayStepReceipt(
                node_id=node_id,
                index=idx,
                action=action,
                mode=step_mode,
                ok=bool(result.get("ok", True)),
                cost_usd=step_cost,
                loop_iterations=loop_iters,
                selector_used=str(step_spec.get("selector") or ""),
                regrounded=regrounded,
                post_state_matched=matched,
                error=str(result.get("error") or ""),
            ).to_dict()
        )

    # Optional final post-state parity check against original trajectory
    if trajectory is not None:
        traj_steps = getattr(trajectory, "steps", None)
        if traj_steps is None and isinstance(trajectory, Mapping):
            traj_steps = trajectory.get("steps")
        if traj_steps:
            final_traj_step = traj_steps[-1]
            final_expected = (
                final_traj_step.get("expected_post_state")
                if isinstance(final_traj_step, Mapping)
                else getattr(final_traj_step, "expected_post_state", None)
            )
            if final_expected and not _post_state_matches(final_expected, last_result):
                mismatches["trajectory_final_state"] = {
                    "expected": final_expected,
                    "actual": last_result.get("post_state") or last_result.get("verified_delta"),
                }

    total_cost = round(deterministic_cost_usd + jev_fallback_cost_usd, 10)
    parity_passed = not mismatches and matched_steps == total_steps
    status = "completed" if parity_passed else "delta_mismatch"
    return ReplayParityReceipt(
        status=status,
        parity_passed=parity_passed,
        matched_steps=matched_steps,
        total_steps=total_steps,
        deterministic_steps=deterministic_steps,
        jev_fallback_steps=jev_fallback_steps,
        deterministic_cost_usd=deterministic_cost_usd,
        jev_fallback_cost_usd=jev_fallback_cost_usd,
        total_cost_usd=total_cost,
        loop_iterations_executed=loop_iterations_executed,
        drift_recoveries=drift_recoveries,
        provenance_sha256=canonical_hash(
            {"plan_id": plan.plan_id, "step_receipts": step_receipts}
        ),
        mismatches=mismatches,
        step_receipts=step_receipts,
        fallback_receipts=fallback_receipts,
    )


@register_trajectory_cell
class ReplayVerifierCell(TrajectoryCell):
    """Drop-in cell that records a lightweight verification summary in metadata."""

    cell_id = "replay_verifier"
    stage = "verify_replay"
    priority = 40

    def apply(self, context: CellContext) -> CellContext:
        if not context.steps:
            ready = False
            reason = "no_steps"
            unverified_step_indices: list[int] = []
        else:
            unverified_step_indices = []
            for idx, step in enumerate(context.steps):
                if not isinstance(step, Mapping) or not _has_verified_post_state(step):
                    step_idx = int(step.get("index", idx)) if isinstance(step, Mapping) else idx
                    unverified_step_indices.append(step_idx)
            if unverified_step_indices:
                ready = False
                reason = "missing_expected_post_state"
            else:
                ready = True
                reason = "ok"
        context.metadata["replay_verifier"] = {
            "ready": ready,
            "reason": reason,
            "unverified_step_indices": unverified_step_indices,
            "step_count": len(context.steps),
            "parameter_count": len(context.parameters),
            "loop_count": len(context.loop_specs),
            "fallback_hook_count": len(context.fallback_hooks),
        }
        return context


__all__ = [
    "ReplayParityReceipt",
    "ReplayStepReceipt",
    "ReplayVerifierCell",
    "verify_compiled_pack",
]
