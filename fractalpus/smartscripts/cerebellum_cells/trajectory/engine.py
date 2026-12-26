"""Procedural Cerebellum replay engine with local self-healing and hybrid escalation."""

from __future__ import annotations

import copy
import hmac
import time
import uuid
from collections.abc import Mapping
from typing import Any

from fractalpus.smartscripts._primitives import (
    _evaluate_condition,
    _utc_now_iso,
)

from ._facade import _facade_attr
from .anchor_ring_match import resolve_local_anchor_ring_drift
from .anchors import HybridNodeAnchor, TrajectoryStep
from .constants import (
    DEFAULT_LOCAL_REPLAY_SLA_MS,
    DEFAULT_SLA_MS,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    PlaybookIntegrityError,
    TierBCompilationBlockedError,
)
from .drift_models import (
    DriftResolution,
    DriftResolver,
    DriftSignal,
    HealProvenanceReceipt,
    StepExecutor,
    _extract_call_usage,
    _invoke_system2_escalator,
    detect_step_drift,
)
from .normalization import is_tier_b_blocked_step
from .playbook import (
    CompiledPlaybook,
    PlaybookRegistry,
    PlaybookVerificationReceipt,
)
from .redact import _sanitize_observed_state
from .validation import (
    _apply_anchor_patch,
    _evaluate_step_postconditions,
    _expected_anchor_dict,
    _render_single_step,
    _validate_expected_schema,
)


def _lookup_playbook(
    registry: PlaybookRegistry | None,
    playbook_id: str,
    target_version: int | None,
) -> tuple[CompiledPlaybook | None, str]:
    if registry is None:
        return None, f"missing playbook_registry for sub-playbook {playbook_id!r}"
    if callable(registry):
        child = registry(playbook_id, target_version)
        if child is None:
            return None, f"sub-playbook {playbook_id!r} (version={target_version}) not found in registry"
    elif isinstance(registry, Mapping):
        child = registry.get(playbook_id)
        if child is None:
            return None, f"sub-playbook {playbook_id!r} not found in registry"
    else:
        return None, f"invalid playbook_registry type: {type(registry).__name__}"
    if target_version is not None and child.version != target_version:
        return (
            None,
            f"sub-playbook {playbook_id!r} version mismatch: expected {target_version}, got {child.version}",
        )
    return child, ""


class ProceduralCerebellumEngine:
    """Executes sealed playbooks locally at $0 tokens and self-heals single-step drift."""

    def __init__(
        self,
        *,
        default_drift_resolver: DriftResolver | None = None,
        sla_ms: float = DEFAULT_SLA_MS,
        playbook_registry: PlaybookRegistry | None = None,
        system1_judge: Any = None,
        system2_escalator: Any = None,
    ) -> None:
        self.default_drift_resolver = default_drift_resolver
        self.sla_ms = float(sla_ms)
        self.playbook_registry = playbook_registry
        self.system1_judge = system1_judge
        self.system2_escalator = system2_escalator

    def replay(
        self,
        playbook: CompiledPlaybook,
        inputs: Mapping[str, Any],
        *,
        step_executor: StepExecutor,
        drift_resolver: DriftResolver | None = None,
        auto_heal: bool = True,
        playbook_registry: PlaybookRegistry | None = None,
        system1_judge: Any = None,
        system2_escalator: Any = None,
        _depth: int = 0,
        _call_stack: tuple[str, ...] = (),
    ) -> tuple[PlaybookVerificationReceipt, CompiledPlaybook, HealProvenanceReceipt | None]:
        t0 = time.perf_counter()
        seal_ok, seal_reason = playbook.verify_seal()
        if not seal_ok:
            raise PlaybookIntegrityError(f"Playbook {playbook.playbook_id!r} failed seal verification: {seal_reason}")

        detect_drift_fn = _facade_attr("detect_step_drift", detect_step_drift)
        resolve_ring_fn = _facade_attr("resolve_local_anchor_ring_drift", resolve_local_anchor_ring_drift)
        invoke_s2_fn = _facade_attr("_invoke_system2_escalator", _invoke_system2_escalator)

        active_resolver = drift_resolver if drift_resolver is not None else self.default_drift_resolver
        active_registry = playbook_registry if playbook_registry is not None else self.playbook_registry
        active_judge = system1_judge if system1_judge is not None else self.system1_judge
        active_escalator = system2_escalator if system2_escalator is not None else self.system2_escalator
        active_stack = _call_stack if _call_stack else (playbook.playbook_id,)

        ok, valid_inputs, err = playbook.validate_inputs(inputs)
        if not ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            receipt = PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=False,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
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
            return receipt, playbook, None

        outputs: dict[str, Any] = {}
        pre_ctx = {"inputs": valid_inputs, "outputs": outputs}
        for cond in playbook.preconditions:
            cond_ok, cond_err = _evaluate_condition(cond, pre_ctx)
            if not cond_ok:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                receipt = PlaybookVerificationReceipt(
                    playbook_id=playbook.playbook_id,
                    version=playbook.version,
                    playbook_sha256=playbook.playbook_sha256,
                    verified=False,
                    dry_run=False,
                    elapsed_ms=elapsed_ms,
                    under_50ms_sla=elapsed_ms < self.sla_ms,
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
                return receipt, playbook, None

        drift_signals: list[dict[str, Any]] = []
        steps_executed = 0
        total_tokens = 0
        total_cost_usd = 0.0
        used_system1_jev = False
        used_system2 = False
        step_outputs_history: list[dict[str, Any]] = []

        def _fail_receipt(
            error_message: str,
            *,
            postconditions_passed: int = 0,
        ) -> PlaybookVerificationReceipt:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return PlaybookVerificationReceipt(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                playbook_sha256=playbook.playbook_sha256,
                verified=False,
                dry_run=False,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=total_tokens,
                estimated_cost_usd=total_cost_usd,
                execution_tier="failed",
                steps_executed=steps_executed,
                postconditions_passed=postconditions_passed,
                postconditions_total=len(playbook.postconditions),
                drift_signals=drift_signals,
                outputs=outputs,
                error_message=error_message,
                timestamp_utc=_utc_now_iso(),
            )

        def _finalize_system2_result(
            s2_raw: Mapping[str, Any],
            step: TrajectoryStep,
            anchor: HybridNodeAnchor | None,
        ) -> tuple[bool, dict[str, Any], str]:
            nonlocal total_tokens, total_cost_usd, used_system2
            s2_tokens, s2_cost = _extract_call_usage(s2_raw, is_jev=False)
            total_tokens += s2_tokens
            total_cost_usd += s2_cost
            used_system2 = True
            if s2_raw.get("ok") is False or s2_raw.get("succeeded") is False:
                return False, {}, str(s2_raw.get("error") or "system2_escalate_failed")
            s2_out = (
                copy.deepcopy(dict(s2_raw["outputs"]))
                if isinstance(s2_raw.get("outputs"), Mapping)
                else {}
            )
            if anchor is not None and anchor.expected_schema:
                schema_ok, schema_violations = _validate_expected_schema(s2_out, anchor.expected_schema)
                if not schema_ok:
                    return False, s2_out, f"system2 schema validation failed: {'; '.join(schema_violations)}"
            candidate_outputs = copy.deepcopy(outputs)
            candidate_outputs.update(s2_out)
            post_violations = _evaluate_step_postconditions(step, valid_inputs, candidate_outputs)
            if post_violations:
                return False, s2_out, f"system2 postcondition failed: {'; '.join(post_violations)}"
            return True, s2_out, ""

        for step_idx, template_step in enumerate(playbook.steps):
            step = _render_single_step(
                template_step,
                valid_inputs,
                step_outputs=step_outputs_history,
                outputs=outputs,
                defer_missing_steps=False,
            )

            # --------------------------------------------------------------
            # Modality: Recursive SmartScript Composition
            # --------------------------------------------------------------
            if step.modality == "smartscript":
                anchor = step.sub_playbook_anchor
                if anchor is None:
                    return _fail_receipt(f"smartscript step {step_idx} missing sub_playbook_anchor"), playbook, None
                if anchor.max_recursion_depth is not None and _depth >= anchor.max_recursion_depth:
                    return (
                        _fail_receipt(
                            f"max_recursion_depth exceeded ({_depth} >= {anchor.max_recursion_depth}) "
                            f"invoking sub-playbook {anchor.target_playbook_id!r}"
                        ),
                        playbook,
                        None,
                    )
                if anchor.target_playbook_id in active_stack:
                    return (
                        _fail_receipt(
                            f"cycle detected invoking sub-playbook {anchor.target_playbook_id!r} "
                            f"with call_stack={list(active_stack)}"
                        ),
                        playbook,
                        None,
                    )
                child, lookup_err = _lookup_playbook(
                    active_registry,
                    anchor.target_playbook_id,
                    anchor.target_version,
                )
                if child is None:
                    return _fail_receipt(lookup_err), playbook, None
                if child.playbook_id in active_stack:
                    return (
                        _fail_receipt(
                            f"cycle detected invoking sub-playbook {child.playbook_id!r} "
                            f"with call_stack={list(active_stack)}"
                        ),
                        playbook,
                        None,
                    )
                child_seal_ok, child_seal_reason = child.verify_seal()
                if not child_seal_ok:
                    raise PlaybookIntegrityError(
                        f"Sub-playbook {child.playbook_id!r} failed seal verification: {child_seal_reason}"
                    )
                if anchor.target_sha256 and not hmac.compare_digest(
                    child.playbook_sha256.lower(),
                    anchor.target_sha256.lower(),
                ):
                    raise PlaybookIntegrityError(
                        f"Sub-playbook {child.playbook_id!r} SHA-256 pin mismatch: "
                        f"expected {anchor.target_sha256}, got {child.playbook_sha256}"
                    )

                child_receipt, _child_playbook, _child_heal = self.replay(
                    child,
                    anchor.input_bindings,
                    step_executor=step_executor,
                    drift_resolver=active_resolver,
                    auto_heal=auto_heal,
                    playbook_registry=active_registry,
                    system1_judge=active_judge,
                    system2_escalator=active_escalator,
                    _depth=_depth + 1,
                    _call_stack=active_stack + (child.playbook_id,),
                )
                steps_executed += 1
                total_tokens += int(child_receipt.tokens_used)
                total_cost_usd += float(child_receipt.estimated_cost_usd)
                if child_receipt.drift_signals:
                    drift_signals.extend(copy.deepcopy(child_receipt.drift_signals))
                if child_receipt.execution_tier == "hybrid_system2_escalate":
                    used_system2 = True
                elif child_receipt.execution_tier == "hybrid_system1_jev":
                    used_system1_jev = True
                if not child_receipt.verified:
                    return (
                        _fail_receipt(
                            f"sub-playbook {child.playbook_id!r} failed: {child_receipt.error_message}"
                        ),
                        playbook,
                        None,
                    )
                child_out = copy.deepcopy(child_receipt.outputs)
                if anchor.output_namespace:
                    outputs[anchor.output_namespace] = child_out
                else:
                    outputs.update(child_out)
                step_outputs_history.append({"outputs": copy.deepcopy(child_out)})
                post_violations = _evaluate_step_postconditions(step, valid_inputs, outputs)
                if post_violations:
                    return (
                        _fail_receipt(
                            f"smartscript step {step_idx} postcondition failed: {'; '.join(post_violations)}"
                        ),
                        playbook,
                        None,
                    )
                continue

            # --------------------------------------------------------------
            # Modality: Hybrid System-1 Judge Node
            # --------------------------------------------------------------
            if step.modality == "system1_judge":
                anchor = step.hybrid_anchor
                if anchor is None:
                    return _fail_receipt(f"system1_judge step {step_idx} missing hybrid_anchor"), playbook, None

                if step.sensitive_redacted and anchor.node_tier == "system1_jev":
                    return _fail_receipt("blocked_sensitive_redacted"), playbook, None

                if anchor.node_tier == "local_code":
                    raw_local = step_executor(step, valid_inputs, outputs)
                    local_res = raw_local if isinstance(raw_local, Mapping) else {}
                    steps_executed += 1
                    signal = detect_drift_fn(
                        step,
                        local_res,
                        playbook,
                        {"inputs": valid_inputs, "outputs": outputs},
                    )
                    if signal is not None:
                        drift_signals.append(signal.to_dict())
                        return _fail_receipt(signal.reason), playbook, None
                    local_out = (
                        copy.deepcopy(dict(local_res["outputs"]))
                        if isinstance(local_res.get("outputs"), Mapping)
                        else {}
                    )
                    if anchor.expected_schema:
                        schema_ok, schema_violations = _validate_expected_schema(
                            local_out, anchor.expected_schema
                        )
                        if not schema_ok:
                            return (
                                _fail_receipt(
                                    f"local_code schema validation failed: {'; '.join(schema_violations)}"
                                ),
                                playbook,
                                None,
                            )
                    outputs.update(local_out)
                    step_outputs_history.append({"outputs": copy.deepcopy(local_out)})
                    continue

                if anchor.node_tier == "system2_escalate":
                    steps_executed += 1
                    if active_escalator is None:
                        return _fail_receipt("missing system2_escalator"), playbook, None
                    escalation_ctx = {
                        "reason": "explicit_system2_escalate",
                        "step_index": step_idx,
                        "modality": step.modality,
                        "node_tier": anchor.node_tier,
                    }
                    s2_raw = invoke_s2_fn(
                        active_escalator,
                        step,
                        valid_inputs,
                        outputs,
                        escalation_ctx,
                    )
                    s2_ok, s2_out, s2_err = _finalize_system2_result(s2_raw, step, anchor)
                    if not s2_ok:
                        return _fail_receipt(s2_err), playbook, None
                    outputs.update(s2_out)
                    step_outputs_history.append({"outputs": copy.deepcopy(s2_out)})
                    continue

                # node_tier == "system1_jev" (hosted API, NEVER local or $0 when tokens > 0)
                steps_executed += 1
                failure_reason = ""
                schema_violations: list[str] = []
                post_violations: list[str] = []
                judge_raw: Mapping[str, Any] = {}

                if active_judge is None:
                    failure_reason = "missing system1_judge"
                else:
                    raw_j = active_judge(step, valid_inputs, outputs)
                    judge_raw = raw_j if isinstance(raw_j, Mapping) else {}
                    j_tokens, j_cost = _extract_call_usage(judge_raw, is_jev=True)
                    total_tokens += j_tokens
                    total_cost_usd += j_cost
                    used_system1_jev = True

                    j_ok = judge_raw.get("ok") is not False and judge_raw.get("succeeded") is not False
                    j_abstained = judge_raw.get("abstained") is True
                    raw_conf = judge_raw.get("confidence")
                    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                        j_conf = float(raw_conf)
                    else:
                        j_conf = 0.0
                    j_out = (
                        copy.deepcopy(dict(judge_raw["outputs"]))
                        if isinstance(judge_raw.get("outputs"), Mapping)
                        else {}
                    )

                    if not j_ok:
                        failure_reason = str(judge_raw.get("error") or "system1_judge_failed")
                    elif j_abstained:
                        failure_reason = "system1_judge_abstained"
                    elif j_conf < anchor.confidence_threshold:
                        failure_reason = (
                            f"system1_judge confidence {j_conf:.4f} < threshold {anchor.confidence_threshold:.4f}"
                        )
                    else:
                        if anchor.expected_schema:
                            schema_ok, schema_violations = _validate_expected_schema(
                                j_out, anchor.expected_schema
                            )
                            if not schema_ok:
                                failure_reason = (
                                    f"system1_judge schema validation failed: {'; '.join(schema_violations)}"
                                )
                        if not failure_reason:
                            candidate_outputs = copy.deepcopy(outputs)
                            candidate_outputs.update(j_out)
                            post_violations = _evaluate_step_postconditions(
                                step, valid_inputs, candidate_outputs
                            )
                            if post_violations:
                                failure_reason = (
                                    f"system1_judge postcondition failed: {'; '.join(post_violations)}"
                                )
                            else:
                                outputs = candidate_outputs
                                step_outputs_history.append({"outputs": copy.deepcopy(j_out)})
                                continue

                # Escalate on System-1 failure/low-confidence/abstention/schema/postcondition failure
                if anchor.fallback_to_system2:
                    if active_escalator is not None:
                        escalation_ctx = {
                            "reason": failure_reason,
                            "step_index": step_idx,
                            "modality": step.modality,
                            "node_tier": anchor.node_tier,
                            "system1_result": copy.deepcopy(dict(judge_raw)),
                            "schema_violations": list(schema_violations),
                            "postcondition_violations": list(post_violations),
                        }
                        s2_raw = invoke_s2_fn(
                            active_escalator,
                            step,
                            valid_inputs,
                            outputs,
                            escalation_ctx,
                        )
                        s2_ok, s2_out, s2_err = _finalize_system2_result(s2_raw, step, anchor)
                        if not s2_ok:
                            return _fail_receipt(s2_err), playbook, None
                        outputs.update(s2_out)
                        step_outputs_history.append({"outputs": copy.deepcopy(s2_out)})
                        continue
                    if auto_heal and active_resolver is not None:
                        esc_signal = DriftSignal(
                            playbook_id=playbook.playbook_id,
                            playbook_version=playbook.version,
                            step_index=step_idx,
                            modality=step.modality,
                            drift_kind="postcondition_mismatch" if post_violations else "execution_error",
                            reason=failure_reason,
                            expected_anchor=_expected_anchor_dict(step),
                            observed_state=_sanitize_observed_state(judge_raw),
                            postcondition_violations=list(post_violations),
                            detected_at_utc=_utc_now_iso(),
                        )
                        drift_signals.append(esc_signal.to_dict())
                        esc_res = active_resolver(esc_signal, template_step, playbook)
                        if esc_res is not None:
                            total_tokens += int(esc_res.tokens_used)
                            total_cost_usd += float(esc_res.estimated_cost_usd)
                        if esc_res is not None and esc_res.resolved and esc_res.patched_step is not None:
                            patched_out = (
                                copy.deepcopy(dict(esc_res.patched_step.outputs))
                                if isinstance(esc_res.patched_step.outputs, Mapping)
                                else {}
                            )
                            outputs.update(patched_out)
                            step_outputs_history.append({"outputs": copy.deepcopy(patched_out)})
                            used_system2 = True
                            continue
                return _fail_receipt(failure_reason), playbook, None

            # --------------------------------------------------------------
            # Modality: Explicit System-2 Escalation Node
            # --------------------------------------------------------------
            if step.modality == "system2_escalate":
                steps_executed += 1
                if active_escalator is None:
                    return _fail_receipt("missing system2_escalator"), playbook, None
                anchor = step.hybrid_anchor
                escalation_ctx = {
                    "reason": "explicit_system2_escalate",
                    "step_index": step_idx,
                    "modality": step.modality,
                    "node_tier": anchor.node_tier if anchor is not None else "system2_escalate",
                }
                s2_raw = invoke_s2_fn(
                    active_escalator,
                    step,
                    valid_inputs,
                    outputs,
                    escalation_ctx,
                )
                s2_ok, s2_out, s2_err = _finalize_system2_result(s2_raw, step, anchor)
                if not s2_ok:
                    return _fail_receipt(s2_err), playbook, None
                outputs.update(s2_out)
                step_outputs_history.append({"outputs": copy.deepcopy(s2_out)})
                continue

            # --------------------------------------------------------------
            # Standard Local Modalities: desktop / browser / cli
            # --------------------------------------------------------------
            raw_result = step_executor(step, valid_inputs, outputs)
            result = raw_result if isinstance(raw_result, Mapping) else {}
            steps_executed += 1

            signal = detect_drift_fn(step, result, playbook, {"inputs": valid_inputs, "outputs": outputs})
            if signal is None:
                step_out: dict[str, Any] = {}
                if isinstance(result.get("outputs"), Mapping):
                    step_out = copy.deepcopy(dict(result["outputs"]))
                    outputs.update(step_out)
                step_outputs_history.append({"outputs": copy.deepcopy(step_out)})
                continue

            drift_signals.append(signal.to_dict())
            if not auto_heal:
                return _fail_receipt(signal.reason), playbook, None

            resolution: DriftResolution | None = None
            allow_local_ring = getattr(active_resolver, "enable_local_anchor_ring", True)
            if (
                allow_local_ring
                and template_step.desktop_anchor is not None
                and template_step.desktop_anchor.has_anchor_ring()
            ):
                raw_frame_rgb = result.get("frame_rgb")
                raw_img_bytes = result.get("image_bytes") or result.get("screenshot_bytes")
                resolution = resolve_ring_fn(
                    signal,
                    template_step,
                    playbook,
                    frame_rgb=raw_frame_rgb if isinstance(raw_frame_rgb, (tuple, list)) and len(raw_frame_rgb) == 3 else None,  # type: ignore[arg-type]
                    image_bytes=bytes(raw_img_bytes) if isinstance(raw_img_bytes, (bytes, bytearray)) else None,
                )

            if resolution is None:
                if active_resolver is None:
                    return _fail_receipt(signal.reason), playbook, None
                resolution = active_resolver(signal, template_step, playbook)
            if resolution is None or not resolution.resolved or resolution.patched_step is None:
                if resolution is not None:
                    total_tokens += int(resolution.tokens_used)
                    total_cost_usd += float(resolution.estimated_cost_usd)
                return (
                    _fail_receipt(
                        resolution.reason if resolution is not None and resolution.reason else "drift_unresolved"
                    ),
                    playbook,
                    None,
                )

            blocked, block_reason = is_tier_b_blocked_step(resolution.patched_step)
            if blocked:
                raise TierBCompilationBlockedError(
                    f"Healed step {step_idx} blocked by Tier-B gate: {block_reason}"
                )

            if resolution.patch_diff:
                patch_from_diff = {
                    field_name: entry["new"]
                    for field_name, entry in resolution.patch_diff.items()
                    if isinstance(entry, Mapping) and "new" in entry
                }
                patched_template_step, _ = _apply_anchor_patch(template_step, patch_from_diff)
            else:
                patched_template_step = copy.deepcopy(resolution.patched_step)

            healed_steps = copy.deepcopy(playbook.steps)
            healed_steps[step_idx] = patched_template_step

            healed_playbook = CompiledPlaybook(
                playbook_id=playbook.playbook_id,
                workflow_name=playbook.workflow_name,
                version=playbook.version + 1,
                parent_version=playbook.version,
                parent_sha256=playbook.playbook_sha256,
                fingerprint=playbook.fingerprint,
                schema_version=playbook.schema_version,
                input_schema=copy.deepcopy(playbook.input_schema),
                preconditions=copy.deepcopy(playbook.preconditions),
                steps=healed_steps,
                postconditions=copy.deepcopy(playbook.postconditions),
                source_trajectory_ids=list(playbook.source_trajectory_ids),
                support_count=playbook.support_count,
                provenance=playbook.provenance,
                compiled_at_utc=_utc_now_iso(),
                heal_history=copy.deepcopy(playbook.heal_history),
            )

            reverified_outputs = copy.deepcopy(outputs)
            reverified_history = copy.deepcopy(step_outputs_history)
            total_tokens += int(resolution.tokens_used)
            total_cost_usd += float(resolution.estimated_cost_usd)

            for tail_idx in range(step_idx, len(healed_playbook.steps)):
                tail_step = _render_single_step(
                    healed_playbook.steps[tail_idx],
                    valid_inputs,
                    step_outputs=reverified_history,
                    outputs=reverified_outputs,
                    defer_missing_steps=False,
                )
                tail_raw = step_executor(tail_step, valid_inputs, reverified_outputs)
                tail_result = tail_raw if isinstance(tail_raw, Mapping) else {}
                steps_executed += 1
                tail_signal = detect_drift_fn(
                    tail_step,
                    tail_result,
                    healed_playbook,
                    {"inputs": valid_inputs, "outputs": reverified_outputs},
                )
                if tail_signal is not None:
                    drift_signals.append(tail_signal.to_dict())
                    outputs = reverified_outputs
                    return (
                        _fail_receipt(f"post-heal reverification failed at step {tail_idx}: {tail_signal.reason}"),
                        playbook,
                        None,
                    )
                tail_out: dict[str, Any] = {}
                if isinstance(tail_result.get("outputs"), Mapping):
                    tail_out = copy.deepcopy(dict(tail_result["outputs"]))
                    reverified_outputs.update(tail_out)
                reverified_history.append({"outputs": copy.deepcopy(tail_out)})

            post_ctx = {"inputs": valid_inputs, "outputs": reverified_outputs}
            passed = 0
            post_errors: list[str] = []
            for cond in healed_playbook.postconditions:
                cond_ok, cond_err = _evaluate_condition(cond, post_ctx)
                if cond_ok:
                    passed += 1
                else:
                    post_errors.append(f"{cond.name}: {cond_err}")

            if passed != len(healed_playbook.postconditions):
                outputs = reverified_outputs
                return _fail_receipt("; ".join(post_errors), postconditions_passed=passed), playbook, None

            heal_receipt = HealProvenanceReceipt(
                heal_id=f"heal-{uuid.uuid4().hex[:12]}",
                playbook_id=healed_playbook.playbook_id,
                old_version=playbook.version,
                new_version=healed_playbook.version,
                old_playbook_sha256=playbook.playbook_sha256,
                new_playbook_sha256="",
                drifted_step_index=step_idx,
                drift_kind=signal.drift_kind,
                drift_reason=signal.reason,
                patch_diff=copy.deepcopy(resolution.patch_diff),
                resolver_name=resolution.resolver_name,
                resolver_kind=resolution.resolver_kind,
                model_id=resolution.model_id,
                jev_call_id=resolution.jev_call_id,
                jev_receipt_sha256=resolution.jev_receipt_sha256,
                heal_latency_ms=resolution.latency_ms,
                heal_tokens_used=resolution.tokens_used,
                heal_cost_usd=resolution.estimated_cost_usd,
                postconditions_reverified=True,
                healed_at_utc=_utc_now_iso(),
            )
            healed_playbook.heal_history.append(heal_receipt.to_dict())
            healed_playbook.seal()
            healed_playbook.heal_history[-1]["new_playbook_sha256"] = healed_playbook.playbook_sha256
            heal_receipt.new_playbook_sha256 = healed_playbook.playbook_sha256

            heal_tier = (
                "local_anchor_ring_heal"
                if resolution.resolver_kind == LOCAL_ANCHOR_RING_RESOLVER_KIND
                else "hosted_jev_vision_heal"
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            receipt = PlaybookVerificationReceipt(
                playbook_id=healed_playbook.playbook_id,
                version=healed_playbook.version,
                playbook_sha256=healed_playbook.playbook_sha256,
                verified=True,
                dry_run=False,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
                tokens_used=total_tokens,
                estimated_cost_usd=total_cost_usd,
                execution_tier=heal_tier,
                steps_executed=steps_executed,
                postconditions_passed=passed,
                postconditions_total=len(healed_playbook.postconditions),
                drift_signals=drift_signals,
                outputs=reverified_outputs,
                timestamp_utc=_utc_now_iso(),
            )
            return receipt, healed_playbook, heal_receipt

        post_ctx = {"inputs": valid_inputs, "outputs": outputs}
        passed = 0
        post_errors = []
        for cond in playbook.postconditions:
            cond_ok, cond_err = _evaluate_condition(cond, post_ctx)
            if cond_ok:
                passed += 1
            else:
                post_errors.append(f"{cond.name}: {cond_err}")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        verified = passed == len(playbook.postconditions)
        if not verified:
            final_tier = "failed"
        elif used_system2:
            final_tier = "hybrid_system2_escalate"
        elif used_system1_jev:
            final_tier = "hybrid_system1_jev"
        else:
            final_tier = "local_deterministic_smartscript"
        receipt = PlaybookVerificationReceipt(
            playbook_id=playbook.playbook_id,
            version=playbook.version,
            playbook_sha256=playbook.playbook_sha256,
            verified=verified,
            dry_run=False,
            elapsed_ms=elapsed_ms,
            under_50ms_sla=elapsed_ms < self.sla_ms,
            under_40ms_sla=elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
            tokens_used=total_tokens,
            estimated_cost_usd=total_cost_usd,
            execution_tier=final_tier,
            steps_executed=steps_executed,
            postconditions_passed=passed,
            postconditions_total=len(playbook.postconditions),
            drift_signals=drift_signals,
            outputs=outputs,
            error_message="; ".join(post_errors),
            timestamp_utc=_utc_now_iso(),
        )
        return receipt, playbook, None


__all__ = [
    "_lookup_playbook",
    "ProceduralCerebellumEngine",
]
