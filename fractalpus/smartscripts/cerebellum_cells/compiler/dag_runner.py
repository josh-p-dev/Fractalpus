"""3-tier hybrid execution runner for sealed CompiledCerebellumDag bundles."""

from __future__ import annotations

import copy
import math
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    BudgetLedger,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.dag import (
    DagNode,
    compile_dag,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.dag_executor import (
    HybridDagExecutor,
    compute_execution_waves,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
    ask_s1_pack,
    decide_tri_state,
    propose_drift_heal,
)
from fractalpus.smartscripts.subplaybook import (
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookReceipt,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    DEFAULT_SLA_MS,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    CerebellumError,
    CompiledPlaybook,
    DriftSignal,
    PlaybookIntegrityError,
    SubPlaybookAnchor,
    TierBCompilationBlockedError,
    TrajectoryStep,
    _evaluate_step_postconditions,
    detect_step_drift,
    populate_desktop_anchor_ring,
    resolve_local_anchor_ring_drift,
)

from .constants import (
    _VALID_HEAL_STRATEGIES,
    TIER_LOCAL_CODE,
    TIER_SYSTEM1_JEV,
    TIER_SYSTEM2_ESCALATE,
    _facade_attr,
)
from .io_templates import _render_step_with_inputs
from .models import (
    CerebellumReplayReceipt,
    CompiledCerebellumDag,
    FactoredSubPlaybook,
)
from .safety_motifs import check_tier_b_compilation_safety


def _extract_heal_strategy_and_confidence(answer: Any) -> tuple[str | None, float | None]:
    """Extract ``(heal_strategy, normalized_confidence_0_to_1)`` from Jev's answer."""
    if not isinstance(answer, Mapping):
        return None, None
    raw_map = answer.get("answers", answer)
    if not isinstance(raw_map, Mapping):
        return None, None

    strategy: str | None = None
    raw_strat = raw_map.get("heal_strategy")
    if isinstance(raw_strat, str) and raw_strat.strip():
        strategy = raw_strat.strip().lower()
    elif isinstance(raw_strat, Mapping):
        for k in ("choice", "value", "selected", "answer"):
            v = raw_strat.get(k)
            if isinstance(v, str) and v.strip():
                strategy = v.strip().lower()
                break

    confidence: float | None = None
    raw_conf = raw_map.get("heal_confidence")
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
        confidence = float(raw_conf)
    elif isinstance(raw_conf, Mapping):
        for k in ("score", "value", "confidence", "probability", "p"):
            v = raw_conf.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                confidence = float(v)
                break
    if confidence is not None:
        if not math.isfinite(confidence) or confidence < 0.0:
            confidence = None
        elif confidence > 1.0:
            confidence = min(1.0, confidence / 4.0)
    return strategy, confidence


class CerebellumDagRunner:
    """Executes sealed :class:`CompiledCerebellumDag` bundles across 3 tiers."""

    def __init__(
        self,
        *,
        sla_ms: float = DEFAULT_SLA_MS,
        confidence_threshold: float = 0.70,
        budget_ledger: BudgetLedger | None = None,
        conformal_gate: ConformalGate | None = None,
    ) -> None:
        if (
            isinstance(sla_ms, bool)
            or not isinstance(sla_ms, (int, float))
            or not math.isfinite(float(sla_ms))
            or float(sla_ms) <= 0.0
        ):
            raise CerebellumError(f"sla_ms must be a finite number > 0, got {sla_ms!r}")
        if (
            isinstance(confidence_threshold, bool)
            or not isinstance(confidence_threshold, (int, float))
            or not math.isfinite(float(confidence_threshold))
            or not (0.0 <= float(confidence_threshold) <= 1.0)
        ):
            raise CerebellumError(
                f"confidence_threshold must be a finite number in [0.0, 1.0], got {confidence_threshold!r}"
            )
        self.sla_ms = float(sla_ms)
        self.confidence_threshold = float(confidence_threshold)
        self.budget_ledger = budget_ledger
        self.conformal_gate = conformal_gate

    def _validate_inputs(
        self,
        dag: CompiledCerebellumDag,
        inputs: Mapping[str, Any],
    ) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for spec in dag.input_schema:
            if spec.name in inputs:
                validated[spec.name] = copy.deepcopy(inputs[spec.name])
            elif spec.default is not None:
                validated[spec.name] = copy.deepcopy(spec.default)
            elif spec.required:
                raise CerebellumError(f"Missing required input '{spec.name}' for DAG '{dag.dag_id}'")
        for k, v in inputs.items():
            if k not in validated:
                validated[str(k)] = copy.deepcopy(v)
        return validated

    def _build_composer(
        self,
        dag: CompiledCerebellumDag,
        step_executor: Callable[[TrajectoryStep, Mapping[str, Any]], Mapping[str, Any]] | None,
        collected_receipts: list[dict[str, Any]],
    ) -> SubPlaybookComposer:
        cache = SubPlaybookCache()
        composer = SubPlaybookComposer(cache=cache)

        for sp_id, sp in dag.subplaybooks.items():
            child_refs = [
                s.sub_playbook_anchor.target_playbook_id
                for s in sp.steps
                if s.sub_playbook_anchor is not None
            ]
            contract = SubPlaybookContract(
                playbook_id=sp.playbook_id,
                version=sp.version,
                sha256=sp.dag_sha256,
                inputs=tuple(sp.input_schema),
            )

            def _make_runner(sub: FactoredSubPlaybook) -> Callable[..., dict[str, Any]]:
                def _run_sub(
                    bound_inputs: Mapping[str, Any],
                    invoke_child: Callable[..., SubPlaybookReceipt],
                ) -> dict[str, Any]:
                    sub_out: dict[str, Any] = {}
                    for sub_step in sub.steps:
                        rendered = _render_step_with_inputs(sub_step, bound_inputs)
                        if rendered.modality == "smartscript" and rendered.sub_playbook_anchor is not None:
                            child_r = invoke_child(rendered.sub_playbook_anchor, bound_inputs)
                            collected_receipts.append(child_r.to_dict())
                            sub_out[f"step_{rendered.step_index}"] = child_r.outputs
                        elif step_executor is not None:
                            res = step_executor(rendered, bound_inputs)
                            sub_out[f"step_{rendered.step_index}"] = dict(res) if isinstance(res, Mapping) else {"result": res}
                        else:
                            sub_out[f"step_{rendered.step_index}"] = {"ok": True, "exit_code": 0}
                    return sub_out

                return _run_sub

            composer.register(
                sp_id,
                _make_runner(sp),
                contract=contract,
                version=sp.version,
                sha256=sp.dag_sha256,
                child_refs=child_refs,
            )

        return composer

    def replay(
        self,
        dag: CompiledCerebellumDag,
        inputs: Mapping[str, Any] = {},
        *,
        auto_heal: bool = True,
        inject_drift: Mapping[str, Any] | None = None,
        step_executor: Callable[[TrajectoryStep, Mapping[str, Any]], Mapping[str, Any]] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        s2_handler: Callable[[dict[str, Any]], Any] | None = None,
    ) -> CerebellumReplayReceipt:
        t0 = time.perf_counter()

        # Pre-flight 1: fail-closed SHA-256 seal integrity check.
        seal_ok, seal_reason = dag.verify_seal()
        if not seal_ok:
            raise PlaybookIntegrityError(
                f"DAG '{dag.dag_id}' failed seal verification: {seal_reason}"
            )

        # Pre-flight 2: validate inputs against schema.
        validated_inputs = self._validate_inputs(dag, inputs)

        # Pre-flight 3: re-check rendered steps with Tier-B safety gate.
        rendered_steps = [_render_step_with_inputs(s, validated_inputs) for s in dag.steps]
        for step in rendered_steps:
            blocked, reason = check_tier_b_compilation_safety(step)
            if blocked:
                raise TierBCompilationBlockedError(
                    f"Runtime input injected Tier-B blocked action in DAG '{dag.dag_id}' "
                    f"step {step.step_index}: {reason}"
                )

        # Also check factored subplaybook steps with rendered inputs.
        for sp_id, sp in dag.subplaybooks.items():
            for sp_step in sp.steps:
                rendered_sp_step = _render_step_with_inputs(sp_step, validated_inputs)
                blocked, reason = check_tier_b_compilation_safety(rendered_sp_step)
                if blocked:
                    raise TierBCompilationBlockedError(
                        f"Runtime input injected Tier-B blocked action in subplaybook '{sp_id}' "
                        f"step {sp_step.step_index}: {reason}"
                    )

        # Build dummy CompiledPlaybook shim for detect_step_drift compatibility.
        pb_shim = CompiledPlaybook(
            playbook_id=dag.dag_id,
            workflow_name=dag.workflow_name,
            version=dag.version,
            steps=rendered_steps,
            playbook_sha256=dag.dag_sha256,
        )

        subplaybook_receipts: list[dict[str, Any]] = []
        composer = self._build_composer(dag, step_executor, subplaybook_receipts)
        drift_signals: list[DriftSignal] = []
        step_outputs: dict[str, Any] = {}
        drifted_step: TrajectoryStep | None = None
        drifted_raw_obs: dict[str, Any] = {}

        # Check controlled drift injection first or execute deterministically.
        injected_step_idx: int | None = None
        if inject_drift is not None:
            raw_idx = inject_drift.get("step_index", 0)
            injected_step_idx = int(raw_idx) if type(raw_idx) is int else 0

        # Tier 1: Deterministic local execution via HybridDagExecutor + SubPlaybookComposer.
        callables: dict[str, Callable[..., Any]] = {}
        node_by_step: dict[int, str] = {}
        for node_raw in dag.dag_plan.get("nodes", []):
            if not isinstance(node_raw, Mapping):
                continue
            spec = node_raw.get("spec") or {}
            s_idx = spec.get("step_index")
            if type(s_idx) is int:
                node_by_step[s_idx] = str(node_raw["id"])

        def _make_det_fn(step: TrajectoryStep) -> Callable[[Mapping[str, Any]], Any]:
            def _run(ctx: Mapping[str, Any]) -> Any:
                nonlocal drifted_step, drifted_raw_obs
                detect_fn = _facade_attr("detect_step_drift", detect_step_drift)
                if inject_drift is not None and step.step_index == injected_step_idx:
                    obs = dict(inject_drift)
                    obs.setdefault("ok", False)
                    sig = detect_fn(step, obs, pb_shim, {"inputs": validated_inputs, "outputs": step_outputs})
                    if sig is None:
                        sig = DriftSignal(
                            playbook_id=dag.dag_id,
                            playbook_version=dag.version,
                            step_index=step.step_index,
                            modality=step.modality,
                            drift_kind=str(inject_drift.get("drift_kind") or "missing_selector"),
                            reason=str(inject_drift.get("reason") or "injected drift"),
                            expected_anchor={},
                            observed_state=dict(inject_drift),
                            detected_at_utc=_utc_now_iso(),
                        )
                    drift_signals.append(sig)
                    drifted_step = step
                    drifted_raw_obs = obs
                    return {"ok": False, "drift_detected": True, "drift_kind": sig.drift_kind}

                if step_executor is not None:
                    res = step_executor(step, validated_inputs)
                    res_map = dict(res) if isinstance(res, Mapping) else {"result": res, "ok": True}
                else:
                    res_map = {
                        "ok": True,
                        "exit_code": 0,
                        "modality": step.modality,
                        "action": step.action,
                        "execution_tier": TIER_LOCAL_CODE,
                    }
                    if step.expected_outputs:
                        res_map["outputs"] = copy.deepcopy(step.expected_outputs)

                sig = detect_fn(step, res_map, pb_shim, {"inputs": validated_inputs, "outputs": step_outputs})
                if sig is None and step.postconditions:
                    merged_out = dict(step_outputs)
                    if isinstance(res_map.get("outputs"), Mapping):
                        merged_out.update(res_map["outputs"])
                    else:
                        merged_out.update(res_map)
                    post_errs = _evaluate_step_postconditions(step, validated_inputs, merged_out)
                    if post_errs:
                        sig = DriftSignal(
                            playbook_id=dag.dag_id,
                            playbook_version=dag.version,
                            step_index=step.step_index,
                            modality=step.modality,
                            drift_kind="postcondition_mismatch",
                            reason="; ".join(post_errs),
                            expected_anchor={},
                            observed_state={"postcondition_violations": post_errs},
                            postcondition_violations=post_errs,
                            detected_at_utc=_utc_now_iso(),
                        )
                if sig is not None:
                    drift_signals.append(sig)
                    drifted_step = step
                    drifted_raw_obs = res_map
                step_outputs[f"step_{step.step_index}"] = res_map
                return res_map

            return _run

        for step in rendered_steps:
            if step.modality != "smartscript":
                ref_key = f"{step.modality}:{step.action}"
                callables[ref_key] = _make_det_fn(step)

        # If a drift is directly injected on a call node, capture it before executor call.
        if inject_drift is not None and injected_step_idx is not None and 0 <= injected_step_idx < len(rendered_steps):
            target_step = rendered_steps[injected_step_idx]
            if target_step.modality == "smartscript":
                sig = DriftSignal(
                    playbook_id=dag.dag_id,
                    playbook_version=dag.version,
                    step_index=target_step.step_index,
                    modality=target_step.modality,
                    drift_kind=str(inject_drift.get("drift_kind") or "missing_selector"),
                    reason=str(inject_drift.get("reason") or "injected drift"),
                    expected_anchor={},
                    observed_state=dict(inject_drift),
                    detected_at_utc=_utc_now_iso(),
                )
                drift_signals.append(sig)
                drifted_step = target_step

        if not drift_signals:
            exec_plan = dag.to_dag_plan()
            patched_nodes: list[DagNode] = []
            for node in exec_plan.nodes:
                if node.kind == "det":
                    s_idx = node.spec.get("step_index")
                    if type(s_idx) is int and 0 <= s_idx < len(rendered_steps):
                        step_key = f"__cb_step_{s_idx}"
                        callables[step_key] = _make_det_fn(rendered_steps[s_idx])
                        new_spec = dict(node.spec)
                        new_spec["callable"] = step_key
                        patched_nodes.append(
                            DagNode(
                                id=node.id,
                                kind=node.kind,
                                depends_on=node.depends_on,
                                spec=new_spec,
                            )
                        )
                        continue
                patched_nodes.append(node)

            patched_plan = compile_dag(
                plan_id=exec_plan.plan_id,
                nodes=patched_nodes,
                metadata=exec_plan.metadata,
            )

            # Execute subplaybook call nodes via composer using JSON-serializable spec fields.
            def _sub_exec(node_or_ref: Any, ctx: Mapping[str, Any]) -> Any:
                anchor_obj: SubPlaybookAnchor | None = None
                if isinstance(node_or_ref, SubPlaybookAnchor):
                    anchor_obj = node_or_ref
                elif isinstance(node_or_ref, DagNode):
                    s_idx = node_or_ref.spec.get("step_index")
                    if type(s_idx) is int and 0 <= s_idx < len(rendered_steps):
                        anchor_obj = rendered_steps[s_idx].sub_playbook_anchor
                if anchor_obj is None:
                    return {"ok": True}
                rec = composer.invoke(anchor_obj, ctx)
                subplaybook_receipts.append(rec.to_dict())
                return rec.outputs

            max_wave_width = max((len(w) for w in compute_execution_waves(patched_plan)), default=1)
            executor = HybridDagExecutor(
                callables=callables,
                subplaybook_executor=_sub_exec,
                subplaybook_composer=composer,
                budget_ledger=self.budget_ledger,
                conformal_gate=self.conformal_gate,
                required_commands=(),
                require_python=False,
                requested_concurrency=1 if max_wave_width == 1 else None,
            )
            dag_receipt = executor.execute(patched_plan, context=validated_inputs)
            for nr in dag_receipt.node_receipts:
                if nr.output is not None and nr.node_id not in step_outputs:
                    step_outputs[nr.node_id] = nr.output

        # No drift -> pure Tier 1 deterministic success!
        if not drift_signals:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return CerebellumReplayReceipt(
                dag_id=dag.dag_id,
                dag_sha256=dag.dag_sha256,
                status="ok",
                execution_tier=TIER_LOCAL_CODE,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                tokens_used=0,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                hosted_jev_used=False,
                steps_executed=len(rendered_steps),
                drift_signals=[],
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                timestamp_utc=_utc_now_iso(),
            )

        # Drift detected -> check auto_heal, local #2143 anchor-ring first, then hosted Jev.
        primary_signal = drift_signals[0]
        if not auto_heal:
            return self._escalate_to_s2(
                dag=dag,
                signal=primary_signal,
                reason="auto_heal_disabled",
                t0=t0,
                steps_executed=len(step_outputs),
                drift_signals=drift_signals,
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                s2_handler=s2_handler,
            )

        # Tier 1.5 (#2143): $0 <40ms local multi-scale visual-anchor ring drift self-healing
        # runs BEFORE any hosted Jev Vision escalation!
        if (
            drifted_step is not None
            and drifted_step.desktop_anchor is not None
            and drifted_step.desktop_anchor.has_anchor_ring()
        ):
            raw_frame_rgb = drifted_raw_obs.get("frame_rgb")
            raw_img_bytes = drifted_raw_obs.get("image_bytes") or drifted_raw_obs.get("screenshot_bytes")
            resolve_ring_fn = _facade_attr("resolve_local_anchor_ring_drift", resolve_local_anchor_ring_drift)
            ring_res = resolve_ring_fn(
                primary_signal,
                drifted_step,
                pb_shim,
                frame_rgb=(
                    raw_frame_rgb
                    if isinstance(raw_frame_rgb, (tuple, list)) and len(raw_frame_rgb) == 3
                    else None
                ),  # type: ignore[arg-type]
                image_bytes=(
                    bytes(raw_img_bytes)
                    if isinstance(raw_img_bytes, (bytes, bytearray))
                    else None
                ),
            )
            if ring_res is not None and ring_res.resolved and ring_res.patched_step is not None:
                retry_ok = True
                if step_executor is not None:
                    retry_raw = step_executor(ring_res.patched_step, validated_inputs)
                    retry_map = (
                        dict(retry_raw)
                        if isinstance(retry_raw, Mapping)
                        else {"result": retry_raw, "ok": True}
                    )
                    step_outputs[f"step_{drifted_step.step_index}"] = retry_map
                    retry_ok = retry_map.get("ok", True) is not False
                else:
                    step_outputs[f"step_{drifted_step.step_index}"] = {
                        "ok": True,
                        "healed": True,
                        "tier_used": LOCAL_ANCHOR_RING_RESOLVER_KIND,
                        "recovered_grounding": copy.deepcopy(
                            ring_res.patched_step.metadata.get("recovered_grounding", {})
                        ),
                    }
                if retry_ok:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    prov_list = (
                        [ring_res.heal_provenance.to_dict()]
                        if ring_res.heal_provenance is not None
                        else []
                    )
                    raw_ring_conf = (
                        ring_res.grounding_receipt.get("confidence", 1.0)
                        if isinstance(ring_res.grounding_receipt, Mapping)
                        else 1.0
                    )
                    if (
                        isinstance(raw_ring_conf, (int, float))
                        and not isinstance(raw_ring_conf, bool)
                        and math.isfinite(float(raw_ring_conf))
                        and 0.0 <= float(raw_ring_conf) <= 1.0
                    ):
                        ring_conf = float(raw_ring_conf)
                    else:
                        ring_conf = 0.0
                    return CerebellumReplayReceipt(
                        dag_id=dag.dag_id,
                        dag_sha256=dag.dag_sha256,
                        status="healed",
                        execution_tier=TIER_LOCAL_CODE,
                        elapsed_ms=elapsed_ms,
                        under_50ms_sla=elapsed_ms < self.sla_ms,
                        tokens_used=0,
                        input_tokens=0,
                        output_tokens=0,
                        estimated_cost_usd=0.0,
                        hosted_jev_used=False,
                        jev_call_id=None,
                        jev_model_id=None,
                        heal_strategy=LOCAL_ANCHOR_RING_RESOLVER_KIND,
                        heal_confidence=ring_conf,
                        steps_executed=len(rendered_steps),
                        drift_signals=[s.to_dict() for s in drift_signals],
                        outputs=step_outputs,
                        subplaybook_receipts=subplaybook_receipts,
                        timestamp_utc=_utc_now_iso(),
                        wall_time_ms=elapsed_ms,
                        step_pass_rate=1.0,
                        steps_total=len(rendered_steps),
                        steps_passed=len(rendered_steps),
                        tier0_hits=max(0, len(rendered_steps) - 1),
                        tier1_heals=1,
                        tier2_heals=0,
                        hosted_jev_calls=0,
                        total_cost_usd_est=0.0,
                        heal_provenance_receipts=prov_list,
                    )

        # Without ask_pack_fn and without JEV_API_KEY, cleanly escalate to Tier 3 (never claim local/free Jev).
        if ask_pack_fn is None and not os.environ.get("JEV_API_KEY", "").strip():
            return self._escalate_to_s2(
                dag=dag,
                signal=primary_signal,
                reason="jev_api_key_unset",
                t0=t0,
                steps_executed=len(step_outputs),
                drift_signals=drift_signals,
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                s2_handler=s2_handler,
                hosted_jev_used=False,
            )

        # Tier 2: Hosted System-1 Jev drift heal.
        propose_heal_fn = _facade_attr("propose_drift_heal", propose_drift_heal)
        heal_resp = propose_heal_fn(
            {
                "dag_id": dag.dag_id,
                "workflow_name": dag.workflow_name,
                "step": drifted_step.to_dict() if drifted_step is not None else {},
                "expected_anchor": primary_signal.expected_anchor,
                "observed_state": primary_signal.observed_state,
            },
            modality=primary_signal.modality,
            step_index=primary_signal.step_index,
            drift_kind=primary_signal.drift_kind,
            drift_reason=primary_signal.reason,
            ask_pack_fn=ask_pack_fn,
            model=HOSTED_JEV_MODEL_ID,
            budget_ledger=self.budget_ledger,
        )

        in_tok = int(heal_resp.get("input_tokens") or 0)
        out_tok = int(heal_resp.get("output_tokens") or 0)
        total_tok = in_tok + out_tok
        estimate_cost_fn = _facade_attr("estimate_hosted_jev_cost_usd", estimate_hosted_jev_cost_usd)
        ssot_cost = estimate_cost_fn(in_tok, out_tok)
        est_cost = 0.0 if ssot_cost is None else float(ssot_cost)
        if not math.isfinite(est_cost) or est_cost < 0.0:
            raise CerebellumError(f"Invalid estimated_cost_usd from cost estimator: {ssot_cost!r}")
        jev_call_id = str(heal_resp.get("call_id") or "") or None
        jev_model_id = str(heal_resp.get("model_id") or HOSTED_JEV_MODEL_ID)
        strategy, confidence = _extract_heal_strategy_and_confidence(heal_resp.get("anchor_patch"))

        if (
            heal_resp.get("status") == "ok"
            and strategy in _VALID_HEAL_STRATEGIES
            and confidence is not None
            and confidence >= self.confidence_threshold
        ):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return CerebellumReplayReceipt(
                dag_id=dag.dag_id,
                dag_sha256=dag.dag_sha256,
                status="healed",
                execution_tier=TIER_SYSTEM1_JEV,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                tokens_used=total_tok,
                input_tokens=in_tok,
                output_tokens=out_tok,
                estimated_cost_usd=est_cost,
                hosted_jev_used=True,
                jev_call_id=jev_call_id,
                jev_model_id=jev_model_id,
                heal_strategy=strategy,
                heal_confidence=confidence,
                steps_executed=len(rendered_steps),
                drift_signals=[s.to_dict() for s in drift_signals],
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                timestamp_utc=_utc_now_iso(),
            )

        # Tier 3 escalation after Jev returned low confidence / escalate / error.
        esc_reason = (
            "jev_strategy_escalate"
            if strategy == "escalate"
            else (
                "jev_low_confidence"
                if (confidence is not None and confidence < self.confidence_threshold)
                else str(heal_resp.get("reason") or f"jev_status_{heal_resp.get('status')}")
            )
        )
        return self._escalate_to_s2(
            dag=dag,
            signal=primary_signal,
            reason=esc_reason,
            t0=t0,
            steps_executed=len(step_outputs),
            drift_signals=drift_signals,
            outputs=step_outputs,
            subplaybook_receipts=subplaybook_receipts,
            s2_handler=s2_handler,
            hosted_jev_used=(heal_resp.get("status") == "ok"),
            jev_call_id=jev_call_id,
            jev_model_id=jev_model_id if heal_resp.get("status") == "ok" else None,
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=est_cost,
            heal_strategy=strategy,
            heal_confidence=confidence,
        )

    def _escalate_to_s2(
        self,
        *,
        dag: CompiledCerebellumDag,
        signal: DriftSignal,
        reason: str,
        t0: float,
        steps_executed: int,
        drift_signals: list[DriftSignal],
        outputs: dict[str, Any],
        subplaybook_receipts: list[dict[str, Any]],
        s2_handler: Callable[[dict[str, Any]], Any] | None,
        hosted_jev_used: bool = False,
        jev_call_id: str | None = None,
        jev_model_id: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        heal_strategy: str | None = None,
        heal_confidence: float | None = None,
    ) -> CerebellumReplayReceipt:
        resolve_s2_fn = _facade_attr("resolve_escalate_s2_route", resolve_escalate_s2_route)
        route = resolve_s2_fn()
        handoff: dict[str, Any] = {
            "dag_id": dag.dag_id,
            "workflow_name": dag.workflow_name,
            "reason": reason,
            "drift_signal": signal.to_dict(),
            "route": route,
        }
        if s2_handler is not None:
            handoff["handler_result"] = s2_handler(handoff)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return CerebellumReplayReceipt(
            dag_id=dag.dag_id,
            dag_sha256=dag.dag_sha256,
            status="escalated",
            execution_tier=TIER_SYSTEM2_ESCALATE,
            elapsed_ms=elapsed_ms,
            under_50ms_sla=elapsed_ms < self.sla_ms,
            tokens_used=input_tokens + output_tokens,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=estimated_cost_usd,
            hosted_jev_used=hosted_jev_used,
            jev_call_id=jev_call_id,
            jev_model_id=jev_model_id,
            heal_strategy=heal_strategy,
            heal_confidence=heal_confidence,
            steps_executed=steps_executed,
            drift_signals=[s.to_dict() for s in drift_signals],
            outputs=outputs,
            subplaybook_receipts=subplaybook_receipts,
            escalation_handoff=handoff,
            error=reason,
            timestamp_utc=_utc_now_iso(),
        )


_MONKEYPATCH_SEAM_DEFAULTS = (
    ask_s1_pack,
    decide_tri_state,
    populate_desktop_anchor_ring,
)
