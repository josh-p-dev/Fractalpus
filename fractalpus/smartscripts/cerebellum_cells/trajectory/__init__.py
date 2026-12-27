"""Static package aggregator and orchestrator for ``fractalpus.smartscripts.cerebellum_cells.trajectory``.

Explicitly imports all 11 sibling cell modules in strict ``_LAYER_PRIORITY``
order, re-exports their public API in ``__all__``, preserves
:func:`collect_all_exports` and monkeypatch seam helpers for the
backward-compatible facade, and exposes :func:`build_trajectory_cell_pipeline`
and :func:`distill_cli_trajectory_batch` for downstream orchestration.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

from . import (
    constants,
    redact,
    validation,
    anchors,
    dhash,
    anchor_ring_match,
    normalization,
    playbook,
    drift_models,
    drift_resolvers,
    engine,
)

_LAYER_PRIORITY: dict[str, int] = {
    "constants": 0,
    "redact": 1,
    "validation": 1,
    "anchors": 2,
    "dhash": 3,
    "anchor_ring_match": 3,
    "normalization": 3,
    "playbook": 4,
    "drift_models": 4,
    "drift_resolvers": 4,
    "engine": 5,
}

_CELL_MODULES: tuple[ModuleType, ...] = (
    constants,
    redact,
    validation,
    anchors,
    dhash,
    anchor_ring_match,
    normalization,
    playbook,
    drift_models,
    drift_resolvers,
    engine,
)


def _is_module_export(mod: ModuleType, name: str, value: Any) -> bool:
    if name.startswith("__") and name.endswith("__"):
        return False
    if isinstance(value, ModuleType):
        return False
    declared = getattr(mod, "__all__", None)
    if declared is not None and name in declared:
        return True
    if name.startswith("_"):
        val_mod = getattr(value, "__module__", None)
        return val_mod == mod.__name__ or (
            name in {"_load_png_rgb", "_MASK_64"} and mod.__name__.endswith(".dhash")
        )
    return getattr(value, "__module__", None) == mod.__name__


def collect_all_exports() -> dict[str, Any]:
    """Return mapping of all public and internal symbols exported by cell modules."""
    exports: dict[str, Any] = {}
    for mod in _CELL_MODULES:
        declared = getattr(mod, "__all__", None)
        if declared is not None:
            for name in declared:
                if hasattr(mod, name):
                    exports[name] = getattr(mod, name)
        for name, value in vars(mod).items():
            if name in exports:
                continue
            if _is_module_export(mod, name, value):
                exports[name] = value
    exports["build_trajectory_cell_pipeline"] = build_trajectory_cell_pipeline
    exports["distill_cli_trajectory_batch"] = distill_cli_trajectory_batch
    return exports


def _build_public_all(exports: dict[str, Any]) -> list[str]:
    """Build deduplicated public ``__all__`` from discovered cell exports."""
    seen: set[str] = set()
    public: list[str] = []
    for name in exports:
        if name.startswith("_") or name in seen:
            continue
        seen.add(name)
        public.append(name)
    return public


def build_trajectory_cell_pipeline() -> dict[str, Any]:
    """Return a structured stage map linking all 11 trajectory cell modules to their live symbols."""
    return {
        "constants": {
            "schema_version": constants.CEREBELLUM_SCHEMA_VERSION,
            "default_sla_ms": constants.DEFAULT_SLA_MS,
            "default_local_replay_sla_ms": constants.DEFAULT_LOCAL_REPLAY_SLA_MS,
            "hosted_jev_vision_model": constants.HOSTED_JEV_VISION_MODEL,
            "local_anchor_ring_resolver_kind": constants.LOCAL_ANCHOR_RING_RESOLVER_KIND,
            "errors": (
                constants.CerebellumError,
                constants.TierBCompilationBlockedError,
                constants.PlaybookIntegrityError,
                constants.DriftDetectedError,
            ),
        },
        "redact": {
            "redact_value": redact._redact_value,
            "redact_string": redact._redact_string,
            "sanitize_observed_state": redact._sanitize_observed_state,
            "atomic_write_json": redact._atomic_write_json,
        },
        "validation": {
            "validate_roi_norm_milli": validation._validate_roi_norm_milli,
            "validate_pixel_hash_anchor": validation._validate_pixel_hash_anchor,
            "validate_sibling_offsets": validation._validate_sibling_offsets,
            "render_single_step": validation._render_single_step,
            "apply_anchor_patch": validation._apply_anchor_patch,
        },
        "anchors": {
            "DesktopAnchor": anchors.DesktopAnchor,
            "BrowserAnchor": anchors.BrowserAnchor,
            "CliAnchor": anchors.CliAnchor,
            "SubPlaybookAnchor": anchors.SubPlaybookAnchor,
            "HybridNodeAnchor": anchors.HybridNodeAnchor,
            "TrajectoryStep": anchors.TrajectoryStep,
            "ActionTrajectory": anchors.ActionTrajectory,
        },
        "dhash": {
            "compute_dhash_hamming": dhash.compute_dhash_hamming,
            "compute_anchor_ring_fingerprints": dhash.compute_anchor_ring_fingerprints,
            "populate_desktop_anchor_ring": dhash.populate_desktop_anchor_ring,
        },
        "anchor_ring_match": {
            "match_anchor_ring_candidates": anchor_ring_match.match_anchor_ring_candidates,
            "resolve_local_anchor_ring_drift": anchor_ring_match.resolve_local_anchor_ring_drift,
        },
        "normalization": {
            "normalize_trajectory": normalization.normalize_trajectory,
            "compute_trajectory_fingerprint": normalization.compute_trajectory_fingerprint,
            "is_tier_b_blocked_step": normalization.is_tier_b_blocked_step,
            "TrajectoryCluster": normalization.TrajectoryCluster,
            "cluster_trajectories": normalization.cluster_trajectories,
        },
        "playbook": {
            "PlaybookVerificationReceipt": playbook.PlaybookVerificationReceipt,
            "CompiledPlaybook": playbook.CompiledPlaybook,
            "ProceduralCerebellumCompiler": playbook.ProceduralCerebellumCompiler,
        },
        "drift_models": {
            "DriftSignal": drift_models.DriftSignal,
            "DriftResolution": drift_models.DriftResolution,
            "HealProvenanceReceipt": drift_models.HealProvenanceReceipt,
            "detect_step_drift": drift_models.detect_step_drift,
        },
        "drift_resolvers": {
            "HostedJevVisionDriftResolver": drift_resolvers.HostedJevVisionDriftResolver,
            "GroundingCascadeDriftResolver": drift_resolvers.GroundingCascadeDriftResolver,
        },
        "engine": {
            "ProceduralCerebellumEngine": engine.ProceduralCerebellumEngine,
        },
    }


def _is_valid_dhash_hex(raw: str) -> bool:
    """Return True when ``raw`` is a non-empty hex perceptual hash of length <= 32."""
    text = str(raw).strip().lower()
    return bool(text) and len(text) <= 32 and constants._HEX_RE.fullmatch(text) is not None


def _extract_template_inputs(
    tmpl_val: Any,
    sample_val: Any,
    declared_params: set[str],
    effective_inputs: dict[str, Any],
) -> None:
    """Extract missing declared template parameter values by matching sample against template."""
    if not isinstance(tmpl_val, str) or "{{" not in tmpl_val:
        return
    full = constants._TEMPLATE_TOKEN_RE.fullmatch(tmpl_val)
    if full is not None:
        key = full.group(1)
        if key in declared_params and key not in effective_inputs:
            effective_inputs[key] = sample_val
        return
    if not isinstance(sample_val, str):
        return
    parts = constants._TEMPLATE_TOKEN_RE.split(tmpl_val)
    if len(parts) < 3:
        return
    regex_parts: list[str] = []
    group_by_key: dict[str, str] = {}
    for idx, part in enumerate(parts):
        if idx % 2 == 0:
            regex_parts.append(re.escape(part))
        else:
            key = part
            if key in group_by_key:
                regex_parts.append(f"(?P={group_by_key[key]})")
            else:
                gname = f"_g{len(group_by_key)}"
                group_by_key[key] = gname
                regex_parts.append(f"(?P<{gname}>.+?)")
    match = re.fullmatch("".join(regex_parts), sample_val, flags=re.DOTALL)
    if match is None:
        return
    for key, gname in group_by_key.items():
        if key in declared_params and key not in effective_inputs:
            effective_inputs[key] = match.group(gname)


def _populate_inferred_replay_inputs(
    compiled_pb: playbook.CompiledPlaybook,
    sample_traj: anchors.ActionTrajectory,
    base_inputs: Mapping[str, Any],
) -> dict[str, Any]:
    """Populate missing declared replay inputs inferred from ``compiled_pb`` templates."""
    effective_inputs = dict(base_inputs)
    declared_params = {spec.name for spec in compiled_pb.input_schema}
    if not declared_params:
        return effective_inputs

    for step_idx, tmpl_step in enumerate(compiled_pb.steps):
        if step_idx >= len(sample_traj.steps):
            break
        sample_step = sample_traj.steps[step_idx]
        if tmpl_step.cli_anchor is not None and sample_step.cli_anchor is not None:
            for arg_idx, tmpl_arg in enumerate(tmpl_step.cli_anchor.argv):
                if arg_idx >= len(sample_step.cli_anchor.argv):
                    break
                _extract_template_inputs(
                    tmpl_arg,
                    sample_step.cli_anchor.argv[arg_idx],
                    declared_params,
                    effective_inputs,
                )
            if tmpl_step.cli_anchor.cwd_pattern and sample_step.cli_anchor.cwd_pattern:
                _extract_template_inputs(
                    tmpl_step.cli_anchor.cwd_pattern,
                    sample_step.cli_anchor.cwd_pattern,
                    declared_params,
                    effective_inputs,
                )
        for pkey, tmpl_val in tmpl_step.params.items():
            if pkey in sample_step.params:
                _extract_template_inputs(
                    tmpl_val,
                    sample_step.params[pkey],
                    declared_params,
                    effective_inputs,
                )
    return effective_inputs


def distill_cli_trajectory_batch(
    trajectories: Sequence[anchors.ActionTrajectory | Mapping[str, Any]],
    *,
    min_support: int = 2,
    require_live_provenance: bool = True,
    step_executor: drift_models.StepExecutor | None = None,
    replay_inputs: Mapping[str, Any] | None = None,
    persist_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Normalize, gate, cluster, compile, optionally replay, and persist a trajectory batch."""
    normalized_trajectories: list[anchors.ActionTrajectory] = []
    blocked_trajectories: list[dict[str, Any]] = []
    anchor_ring_checks: list[dict[str, Any]] = []

    for raw_item in trajectories:
        if isinstance(raw_item, Mapping):
            traj = anchors.ActionTrajectory.from_dict(raw_item)
        elif isinstance(raw_item, anchors.ActionTrajectory):
            traj = raw_item
        else:
            raise constants.CerebellumError(
                f"Expected ActionTrajectory or mapping, got {type(raw_item).__name__}"
            )

        # Fail-closed: run Tier-B gating on unredacted steps before normalization/redaction.
        blocked_steps: list[dict[str, Any]] = []
        for raw_step in traj.steps:
            if not isinstance(raw_step, anchors.TrajectoryStep):
                raise constants.CerebellumError(
                    f"Expected TrajectoryStep, got {type(raw_step).__name__}"
                )
            is_blocked, block_reason = normalization.is_tier_b_blocked_step(raw_step)
            if is_blocked:
                blocked_steps.append(
                    {
                        "step_index": raw_step.step_index,
                        "modality": raw_step.modality,
                        "action": raw_step.action,
                        "reason": redact._redact_string(block_reason),
                    }
                )

        if blocked_steps:
            blocked_trajectories.append(
                redact._redact_value(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "blocked_steps": blocked_steps,
                    }
                )
            )
            continue

        norm_traj = normalization.normalize_trajectory(traj)

        for step in norm_traj.steps:
            if step.desktop_anchor is not None:
                anchor = step.desktop_anchor
                validated_roi = validation._validate_roi_norm_milli(anchor.roi_norm_milli)
                pixel_invalid = bool(anchor.pixel_hash_anchor) and not _is_valid_dhash_hex(
                    anchor.pixel_hash_anchor
                )
                inner_invalid = bool(anchor.inner_ring_dhash) and not _is_valid_dhash_hex(
                    anchor.inner_ring_dhash
                )
                outer_invalid = bool(anchor.outer_ring_dhash) and not _is_valid_dhash_hex(
                    anchor.outer_ring_dhash
                )
                self_hamming: int | None = None
                if anchor.inner_ring_dhash and anchor.pixel_hash_anchor:
                    self_hamming = dhash.compute_dhash_hamming(
                        anchor.inner_ring_dhash,
                        anchor.pixel_hash_anchor,
                    )
                hamming_ok = (
                    self_hamming is None
                    or self_hamming <= constants.DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING
                )
                ring_ready = False
                ring_confidence: float | None = None
                if (
                    anchor.has_anchor_ring()
                    and not (pixel_invalid or inner_invalid or outer_invalid)
                    and hamming_ok
                ):
                    ring_check = anchor_ring_match.match_anchor_ring_candidates(
                        anchor,
                        candidates=[
                            {
                                "roi_norm_milli": validated_roi or (0, 0, 0, 0),
                                "inner_ring_dhash": anchor.inner_ring_dhash or anchor.pixel_hash_anchor,
                                "outer_ring_dhash": anchor.outer_ring_dhash,
                                "sibling_offsets": anchor.sibling_offsets,
                            }
                        ],
                    )
                    ring_ready = bool(ring_check.get("hit"))
                    ring_confidence = float(ring_check.get("confidence", 0.0))
                anchor_ring_checks.append(
                    {
                        "trajectory_id": norm_traj.trajectory_id,
                        "step_index": step.step_index,
                        "roi_norm_milli": list(validated_roi) if validated_roi is not None else None,
                        "self_hamming": self_hamming,
                        "ring_ready": ring_ready,
                        "ring_confidence": ring_confidence,
                    }
                )

        normalized_trajectories.append(norm_traj)

    clusters = normalization.cluster_trajectories(
        normalized_trajectories,
        min_support=min_support,
        require_live_provenance=require_live_provenance,
    )
    compiler = playbook.ProceduralCerebellumCompiler(
        min_support=min_support,
        require_live_provenance=require_live_provenance,
        max_dry_run_ms=constants.DEFAULT_SLA_MS,
    )
    fallback_resolver = drift_resolvers.HostedJevVisionDriftResolver(
        model_id=constants.HOSTED_JEV_VISION_MODEL,
    )
    cascade_resolver = drift_resolvers.GroundingCascadeDriftResolver(
        vision_handler=None,
    )
    replay_engine = engine.ProceduralCerebellumEngine(
        default_drift_resolver=cascade_resolver,
        sla_ms=constants.DEFAULT_SLA_MS,
    )

    compiled_playbooks: list[dict[str, Any]] = []
    drift_diagnostics: list[dict[str, Any]] = []
    replay_results: list[dict[str, Any]] = []

    for cluster in clusters:
        compiled_pb, compile_receipt = compiler.compile_cluster(cluster)
        sample_traj = cluster.trajectories[0]
        for step in sample_traj.steps:
            observed_result: dict[str, Any] = {"outputs": step.outputs}
            for obs_key in (
                "stdout",
                "dom_state",
                "dom_text",
                "observed_url",
                "observed_window_title",
                "exit_code",
                "observed_pixel_hash",
                "pixel_hash",
            ):
                if obs_key in step.outputs:
                    observed_result[obs_key] = step.outputs[obs_key]
                elif obs_key in step.metadata:
                    observed_result[obs_key] = step.metadata[obs_key]

            missing_cli_stdout = (
                step.cli_anchor is not None
                and bool(step.cli_anchor.stdout_contains or step.cli_anchor.stdout_regex)
                and "stdout" not in observed_result
            )
            missing_browser_dom = (
                step.browser_anchor is not None
                and bool(step.browser_anchor.dom_assertion)
                and not (
                    isinstance(observed_result.get("dom_state"), Mapping)
                    or "dom_text" in observed_result
                )
            )
            has_recorded_evidence = any(k != "outputs" for k in observed_result)
            if has_recorded_evidence and not missing_cli_stdout and not missing_browser_dom:
                step_signal = drift_models.detect_step_drift(
                    step,
                    observed_result,
                    compiled_pb,
                    {"inputs": sample_traj.inputs, "outputs": sample_traj.outputs},
                )
                if isinstance(step_signal, drift_models.DriftSignal):
                    drift_diagnostics.append(step_signal.to_dict())

        compiled_playbooks.append(
            {
                "cluster_id": cluster.cluster_id,
                "playbook_id": compiled_pb.playbook_id,
                "version": compiled_pb.version,
                "playbook_sha256": compiled_pb.playbook_sha256,
                "support_count": compiled_pb.support_count,
                "verification_receipt": compile_receipt.to_dict(),
            }
        )

        if step_executor is not None:
            effective_inputs = (
                dict(replay_inputs)
                if replay_inputs is not None
                else _populate_inferred_replay_inputs(compiled_pb, sample_traj, sample_traj.inputs)
            )
            replay_receipt, final_pb, heal_receipt = replay_engine.replay(
                compiled_pb,
                effective_inputs,
                step_executor=step_executor,
            )
            parsed_signals = [
                drift_models.DriftSignal.from_dict(sig).to_dict()
                for sig in replay_receipt.drift_signals
            ]
            replay_results.append(
                {
                    "playbook_id": final_pb.playbook_id,
                    "version": final_pb.version,
                    "playbook_sha256": final_pb.playbook_sha256,
                    "receipt": replay_receipt.to_dict(),
                    "drift_signals": parsed_signals,
                    "heal_provenance": heal_receipt.to_dict() if heal_receipt is not None else None,
                }
            )

    report: dict[str, Any] = {
        "schema_version": constants.CEREBELLUM_SCHEMA_VERSION,
        "input_count": len(trajectories),
        "normalized_count": len(normalized_trajectories),
        "blocked_trajectories": blocked_trajectories,
        "cluster_count": len(clusters),
        "compiled_playbooks": compiled_playbooks,
        "anchor_ring_checks": anchor_ring_checks,
        "drift_diagnostics": drift_diagnostics,
        "replay_results": replay_results,
        "resolvers": {
            "primary": cascade_resolver.resolver_name,
            "fallback": fallback_resolver.resolver_name,
            "fallback_model_id": fallback_resolver.model_id,
        },
    }

    redacted_report: dict[str, Any] = redact._redact_value(report)
    if persist_dir is not None:
        report_path = Path(persist_dir) / "trajectory_batch_report.json"
        redacted_report["persisted_report_path"] = redact._redact_value(str(report_path))
        redact._atomic_write_json(report_path, redacted_report)

    return redacted_report


_ALL_EXPORTS: dict[str, Any] = collect_all_exports()
globals().update(_ALL_EXPORTS)
__all__: list[str] = _build_public_all(_ALL_EXPORTS)
