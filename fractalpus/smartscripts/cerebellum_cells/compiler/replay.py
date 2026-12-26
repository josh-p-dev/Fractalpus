"""Grounding-cascade replay helpers for compiled Procedural Cerebellum DAGs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import copy
import time
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.trajectory_cerebellum import (
    DEFAULT_SLA_MS,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    CompiledPlaybook,
    DriftSignal,
    GroundingCascadeDriftResolver,
    PlaybookIntegrityError,
    TierBCompilationBlockedError,
    TrajectoryStep,
    detect_step_drift,
)

from .constants import (
    TIER_LOCAL_CODE,
    TIER_SYSTEM1_JEV,
    _facade_attr,
)
from .dag_runner import CerebellumDagRunner
from .io_templates import _render_step_with_inputs
from .models import CerebellumReplayReceipt, CompiledCerebellumDag
from .safety_motifs import check_tier_b_compilation_safety


def _invoke_drift_injector(
    drift_injector: Callable[..., Any] | Mapping[int, Any] | None,
    step: TrajectoryStep,
    context: Mapping[str, Any],
) -> Any:
    if drift_injector is None:
        return None
    if isinstance(drift_injector, Mapping):
        return drift_injector.get(step.step_index)
    if callable(drift_injector):
        try:
            return drift_injector(step, step.step_index, context)
        except TypeError:
            try:
                return drift_injector(step, step.step_index)
            except TypeError:
                return drift_injector(step)
    return None


def _coerce_drift_signal(
    raw: Any,
    dag: CompiledCerebellumDag,
    step: TrajectoryStep,
) -> DriftSignal:
    if isinstance(raw, DriftSignal):
        return raw
    payload = dict(raw) if isinstance(raw, Mapping) else {"detail": raw}
    expected_anchor: dict[str, Any] = {}
    if isinstance(payload.get("expected_anchor"), Mapping):
        expected_anchor = dict(payload["expected_anchor"])
    elif step.browser_anchor is not None:
        expected_anchor = step.browser_anchor.to_dict()
    elif step.desktop_anchor is not None:
        expected_anchor = step.desktop_anchor.to_dict()
    elif step.cli_anchor is not None:
        expected_anchor = step.cli_anchor.to_dict()
    observed_state = (
        dict(payload["observed_state"])
        if isinstance(payload.get("observed_state"), Mapping)
        else payload
    )
    return DriftSignal(
        playbook_id=dag.dag_id,
        playbook_version=dag.version,
        step_index=step.step_index,
        modality=step.modality,
        drift_kind=str(payload.get("drift_kind") or "missing_selector"),
        reason=str(payload.get("reason") or "injected drift"),
        expected_anchor=expected_anchor,
        observed_state=observed_state,
        detected_at_utc=_utc_now_iso(),
    )


def replay_compiled_cerebellum(
    compiled_dag: CompiledCerebellumDag,
    *,
    step_executor: Callable[..., Mapping[str, Any]] | None = None,
    inputs: Mapping[str, Any] | None = None,
    grounding_cascade: Any | None = None,
    drift_injector: Callable[..., Any] | Mapping[int, Any] | None = None,
    baseline_open_loop_ms: float | None = None,
    baseline_llm_calls: int | None = None,
) -> CerebellumReplayReceipt:
    """Replay a sealed :class:`CompiledCerebellumDag` with tiered grounding drift recovery."""
    t0 = time.perf_counter()

    seal_ok, seal_reason = compiled_dag.verify_seal()
    if not seal_ok:
        raise PlaybookIntegrityError(
            f"DAG '{compiled_dag.dag_id}' failed seal verification: {seal_reason}"
        )

    if grounding_cascade is not None:
        resolver = GroundingCascadeDriftResolver(cascade=grounding_cascade)
    elif compiled_dag.drift_resolver is not None:
        resolver = compiled_dag.drift_resolver
    else:
        resolver = GroundingCascadeDriftResolver()

    raw_inputs = dict(inputs) if inputs is not None else {}
    runner = CerebellumDagRunner()
    validated_inputs = runner._validate_inputs(compiled_dag, raw_inputs)

    rendered_steps = [_render_step_with_inputs(s, validated_inputs) for s in compiled_dag.steps]
    for step in rendered_steps:
        blocked, reason = check_tier_b_compilation_safety(step)
        if blocked:
            raise TierBCompilationBlockedError(
                f"Runtime input injected Tier-B blocked action in DAG '{compiled_dag.dag_id}' "
                f"step {step.step_index}: {reason}"
            )

    pb_shim = CompiledPlaybook(
        playbook_id=compiled_dag.dag_id,
        workflow_name=compiled_dag.workflow_name,
        version=compiled_dag.version,
        steps=rendered_steps,
        playbook_sha256=compiled_dag.dag_sha256,
    )

    step_outputs: dict[str, Any] = {}
    drift_signals: list[DriftSignal] = []
    heal_provenance_receipts: list[dict[str, Any]] = []
    steps_passed = 0
    tier0_hits = 0
    tier1_heals = 0
    tier2_heals = 0
    hosted_jev_calls = 0
    total_cost_usd_est = 0.0
    tokens_used = 0
    input_tokens = 0
    output_tokens = 0
    jev_model_id: str | None = None
    last_heal_strategy: str | None = None
    last_heal_confidence: float | None = None
    last_error = ""

    detect_fn = _facade_attr("detect_step_drift", detect_step_drift)

    for step in rendered_steps:
        ctx = {"inputs": validated_inputs, "outputs": step_outputs}
        injected = _invoke_drift_injector(drift_injector, step, ctx)

        sig: DriftSignal | None = None
        res_map: dict[str, Any] = {}
        if injected is not None:
            sig = _coerce_drift_signal(injected, compiled_dag, step)
        else:
            if step_executor is not None:
                raw_res = step_executor(step, validated_inputs)
                res_map = (
                    dict(raw_res)
                    if isinstance(raw_res, Mapping)
                    else {"result": raw_res, "ok": True}
                )
            else:
                res_map = {
                    "ok": True,
                    "exit_code": 0,
                    "modality": step.modality,
                    "action": step.action,
                }
            sig = detect_fn(step, res_map, pb_shim, ctx)

        if sig is not None:
            drift_signals.append(sig)
            resolution = resolver(sig, step, pb_shim)
            res_meta = getattr(resolution, "metadata", None)
            meta_map = res_meta if isinstance(res_meta, Mapping) else {}

            prov = (
                getattr(resolution, "heal_provenance", None)
                or getattr(resolution, "provenance_receipt", None)
                or meta_map.get("heal_provenance")
                or meta_map.get("provenance_receipt")
                or meta_map.get("heal_provenance_receipt")
            )
            if isinstance(prov, Mapping):
                heal_provenance_receipts.append(copy.deepcopy(dict(prov)))
            elif prov is not None and hasattr(prov, "to_dict") and callable(prov.to_dict):
                heal_provenance_receipts.append(copy.deepcopy(dict(prov.to_dict())))

            tier_used = str(
                getattr(resolution, "tier_used", None)
                or meta_map.get("tier_used")
                or ""
            )
            resolver_kind = str(
                getattr(resolution, "resolver_kind", None)
                or meta_map.get("resolver_kind")
                or ""
            )
            est_cost = float(getattr(resolution, "estimated_cost_usd", 0.0) or 0.0)
            in_tok = int(getattr(resolution, "input_tokens", 0) or meta_map.get("input_tokens", 0) or 0)
            out_tok = int(getattr(resolution, "output_tokens", 0) or meta_map.get("output_tokens", 0) or 0)
            input_tokens += in_tok
            output_tokens += out_tok
            tokens_used += in_tok + out_tok

            if tier_used == "tier2_hosted_jev_vision" or resolver_kind == "hosted_api":
                tier2_heals += 1
                hosted_jev_calls += 1
                total_cost_usd_est += est_cost
                jev_model_id = str(
                    getattr(resolution, "model_id", None)
                    or meta_map.get("model_id")
                    or HOSTED_JEV_MODEL_ID
                )
            elif tier_used in {"tier1_visual_local", LOCAL_ANCHOR_RING_RESOLVER_KIND} or resolver_kind == LOCAL_ANCHOR_RING_RESOLVER_KIND:
                tier1_heals += 1
            else:
                tier0_hits += 1

            raw_strat = getattr(resolution, "strategy", None) or meta_map.get("strategy")
            if raw_strat is not None:
                last_heal_strategy = str(raw_strat)
            raw_conf = getattr(resolution, "confidence", None)
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                last_heal_confidence = float(raw_conf)

            if getattr(resolution, "resolved", False):
                if step_executor is not None:
                    retry_step = getattr(resolution, "patched_step", None) or step
                    retry_raw = step_executor(retry_step, validated_inputs)
                    retry_map = (
                        dict(retry_raw)
                        if isinstance(retry_raw, Mapping)
                        else {"result": retry_raw, "ok": True}
                    )
                    step_outputs[f"step_{step.step_index}"] = retry_map
                    if retry_map.get("ok", True) is not False:
                        steps_passed += 1
                    else:
                        last_error = str(retry_map.get("error") or sig.reason)
                else:
                    steps_passed += 1
                    step_outputs[f"step_{step.step_index}"] = {
                        "ok": True,
                        "healed": True,
                        "tier_used": tier_used,
                    }
            else:
                last_error = str(getattr(resolution, "reason", None) or sig.reason)
                step_outputs[f"step_{step.step_index}"] = {
                    "ok": False,
                    "drift_kind": sig.drift_kind,
                    "resolved": False,
                    "error": last_error,
                }
        else:
            step_outputs[f"step_{step.step_index}"] = res_map
            if res_map.get("ok", True) is not False:
                tier0_hits += 1
                steps_passed += 1
            else:
                last_error = str(res_map.get("error") or "step_failed")

    wall_time_ms = (time.perf_counter() - t0) * 1000.0
    steps_total = len(rendered_steps)
    step_pass_rate = (steps_passed / steps_total) if steps_total > 0 else 1.0
    speedup_vs_open_loop = (
        (float(baseline_open_loop_ms) / max(wall_time_ms, 1e-6))
        if (baseline_open_loop_ms is not None and baseline_open_loop_ms > 0)
        else None
    )
    llm_call_reduction_pct = (
        (((baseline_llm_calls - hosted_jev_calls) / baseline_llm_calls) * 100.0)
        if (baseline_llm_calls is not None and baseline_llm_calls > 0)
        else None
    )

    execution_tier = TIER_SYSTEM1_JEV if tier2_heals > 0 else TIER_LOCAL_CODE
    if steps_passed == steps_total and tier1_heals == 0 and tier2_heals == 0:
        status = "ok"
    elif steps_passed == steps_total:
        status = "healed"
    elif steps_passed > 0:
        status = "partial"
    else:
        status = "escalated"

    return CerebellumReplayReceipt(
        dag_id=compiled_dag.dag_id,
        dag_sha256=compiled_dag.dag_sha256,
        status=status,
        execution_tier=execution_tier,
        elapsed_ms=wall_time_ms,
        under_50ms_sla=wall_time_ms < DEFAULT_SLA_MS,
        tokens_used=tokens_used,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost_usd=total_cost_usd_est,
        hosted_jev_used=(hosted_jev_calls > 0),
        jev_model_id=jev_model_id,
        heal_strategy=last_heal_strategy,
        heal_confidence=last_heal_confidence,
        steps_executed=steps_total,
        drift_signals=[s.to_dict() for s in drift_signals],
        outputs=step_outputs,
        error=last_error,
        timestamp_utc=_utc_now_iso(),
        wall_time_ms=wall_time_ms,
        step_pass_rate=step_pass_rate,
        steps_total=steps_total,
        steps_passed=steps_passed,
        tier0_hits=tier0_hits,
        tier1_heals=tier1_heals,
        tier2_heals=tier2_heals,
        hosted_jev_calls=hosted_jev_calls,
        total_cost_usd_est=total_cost_usd_est,
        speedup_vs_open_loop=speedup_vs_open_loop,
        llm_call_reduction_pct=llm_call_reduction_pct,
        heal_provenance_receipts=heal_provenance_receipts,
    )
