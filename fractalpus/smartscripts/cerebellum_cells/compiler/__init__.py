"""Static + dynamic importlib cell wiring and re-export surface for Procedural Cerebellum compiler cells."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import importlib
from pathlib import Path
from typing import Any

from . import (
    auto_compiler,
    constants,
    dag_runner,
    demotion_compiler,
    demotion_rules,
    demotion_verifier,
    ingest,
    io_templates,
    models,
    replay,
    safety_motifs,
)

_STATIC_CELL_MODULES = (
    auto_compiler,
    constants,
    dag_runner,
    demotion_compiler,
    demotion_rules,
    demotion_verifier,
    ingest,
    io_templates,
    models,
    replay,
    safety_motifs,
)

_EXPORTS: list[str] = []
_EXPORTED_SET: set[str] = set()


def _discover_and_export() -> None:
    pkg_dir = Path(__file__).parent
    target_globals: dict[str, Any] = globals()
    seen_stems: set[str] = set()
    ordered_modules: list[Any] = []
    for mod in _STATIC_CELL_MODULES:
        stem = mod.__name__.rsplit(".", 1)[-1]
        seen_stems.add(stem)
        ordered_modules.append(mod)
    for path in sorted(pkg_dir.glob("*.py")):
        stem = path.stem
        if stem.startswith("_") or stem in seen_stems:
            continue
        seen_stems.add(stem)
        ordered_modules.append(importlib.import_module(f"{__name__}.{stem}"))

    for mod in ordered_modules:
        mod_all = getattr(mod, "__all__", None)
        names = (
            list(mod_all)
            if mod_all is not None
            else [n for n in dir(mod) if not n.startswith("_")]
        )
        for name in names:
            target_globals[name] = getattr(mod, name)
            if name not in _EXPORTED_SET:
                _EXPORTED_SET.add(name)
                _EXPORTS.append(name)


_discover_and_export()


def distill_and_verify_trajectories(
    *,
    ghost_traces: Sequence[Any] | Any = (),
    cognitive_traces: Sequence[Any] | Path | str = (),
    trajectories: Sequence[Any] = (),
    outcome_labels: Mapping[str, Any] | Path | str | Sequence[Any] | None = None,
    min_support: int = 2,
    require_verified: bool = True,
    require_live_provenance: bool = True,
    factor_motifs: bool = True,
    min_motif_len: int = 2,
    min_motif_occurrences: int = 2,
    enable_action_demotion: bool = True,
    demotion_rules_override: Sequence[Any] | None = None,
    verify_equivalence: bool = False,
    equivalence_workspace_dir: Path | str | None = None,
    replay_mode: str | None = None,
    replay_inputs: Mapping[str, Any] | None = None,
    step_executor: Callable[..., Mapping[str, Any]] | None = None,
    grounding_cascade: Any | None = None,
    store_dir: Path | str = constants.DEFAULT_CEREBELLUM_STORE_DIR,
    persist: bool = False,
    report_path: Path | str | None = None,
    existing_store_file: Path | str | None = None,
) -> dict[str, Any]:
    """Ingest, gate, optionally demote/verify, compile, and replay cerebellum trajectories."""
    existing_records: list[Any] = []
    if existing_store_file is not None:
        existing_records = io_templates._read_json_or_jsonl(Path(existing_store_file))

    ingested = ingest.ingest_multi_source_traces(
        ghost_traces=ghost_traces,
        cognitive_traces=cognitive_traces,
        trajectories=trajectories,
        outcome_labels=outcome_labels,
        require_verified=False,
    )

    demotion_comp = demotion_compiler.ActionSpaceDemotionCompiler(
        rules=(
            demotion_rules_override
            if demotion_rules_override is not None
            else demotion_rules.DEFAULT_DEMOTION_RULES
        )
    )

    safe_trajectories: list[Any] = []
    pre_blocked: list[dict[str, Any]] = []
    equivalence_receipts: list[dict[str, Any]] = []
    rejected_equivalence: list[dict[str, Any]] = []

    for traj in ingested:
        if require_verified and not traj.is_verified_deterministic():
            safe_trajectories.append(traj)
            continue

        blocked_reason = ""
        for step in traj.steps:
            is_blocked, reason = safety_motifs.check_tier_b_compilation_safety(step)
            if is_blocked:
                blocked_reason = f"step {step.step_index}: {reason}"
                break
        if blocked_reason:
            pre_blocked.append(
                {
                    "trajectory_id": traj.trajectory_id,
                    "workflow_name": traj.workflow_name,
                    "reason": blocked_reason,
                }
            )
            continue

        if require_live_provenance and traj.provenance != "live_execution":
            safe_trajectories.append(traj)
            continue

        if verify_equivalence and enable_action_demotion:
            dem_traj, _dem_report = demotion_comp.demote_trajectory(traj)
            eq_receipt = demotion_verifier.verify_demotion_equivalence(
                traj.steps,
                dem_traj.steps,
                workspace_dir=equivalence_workspace_dir,
            )
            equivalence_receipts.append(eq_receipt.to_dict())
            if not eq_receipt.equivalent or bool(eq_receipt.blocked_reasons):
                rejected_equivalence.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "equivalent": bool(eq_receipt.equivalent),
                        "blocked_reasons": list(eq_receipt.blocked_reasons),
                    }
                )
                continue

        safe_trajectories.append(traj)

    compiler = auto_compiler.CerebellumAutoCompiler(
        min_support=min_support,
        require_verified=require_verified,
        require_live_provenance=require_live_provenance,
        factor_motifs=factor_motifs,
        min_motif_len=min_motif_len,
        min_motif_occurrences=min_motif_occurrences,
        enable_action_demotion=enable_action_demotion,
        demotion_compiler=demotion_comp,
        store_dir=store_dir,
    )
    report = compiler.compile(
        trajectories=safe_trajectories,
        persist=persist,
    )
    if not isinstance(report, models.CerebellumCompileReport):
        raise TypeError(
            "Expected CerebellumCompileReport from CerebellumAutoCompiler.compile, "
            f"got {type(report).__name__}"
        )

    if pre_blocked:
        report.blocked_tier_b = pre_blocked + report.blocked_tier_b
    if pre_blocked or rejected_equivalence:
        report.total_ingested = len(ingested)

    replay_receipts: list[dict[str, Any]] = []
    if replay_mode is not None:
        if replay_mode in {"dag", "runner"}:
            runner = dag_runner.CerebellumDagRunner()
            for dag in report.compiled_dags:
                receipt = runner.replay(
                    dag,
                    replay_inputs or {},
                    step_executor=step_executor,
                )
                replay_receipts.append(receipt.to_dict())
        elif replay_mode in {"cascade", "replay"}:
            for dag in report.compiled_dags:
                receipt = replay.replay_compiled_cerebellum(
                    dag,
                    step_executor=step_executor,
                    inputs=replay_inputs,
                    grounding_cascade=grounding_cascade,
                )
                replay_receipts.append(receipt.to_dict())
        else:
            raise ValueError(f"Unsupported replay_mode: {replay_mode!r}")

    from ..trajectory.redact import _redact_value

    payload: dict[str, Any] = {
        "report": report.to_dict(),
        "equivalence_receipts": equivalence_receipts,
        "rejected_equivalence": rejected_equivalence,
        "replay_receipts": replay_receipts,
        "existing_store_count": len(existing_records),
        "store_dir": str(store_dir),
    }
    if report_path is not None:
        payload["report_path"] = str(Path(report_path))
    redacted_payload: dict[str, Any] = _redact_value(payload)
    if report_path is not None:
        io_templates._atomic_write_json(Path(report_path), redacted_payload)
    return redacted_payload


def get_compiler_cell_surface() -> dict[str, Any]:
    """Return the structured public symbol surface across all 11 compiler cells."""
    return {
        "auto_compiler": {
            "CerebellumAutoCompiler": auto_compiler.CerebellumAutoCompiler,
            "compile_from_ghost_traces": auto_compiler.compile_from_ghost_traces,
        },
        "constants": {
            "CEREBELLUM_BUNDLE_FORMAT": constants.CEREBELLUM_BUNDLE_FORMAT,
            "CEREBELLUM_DAG_SCHEMA_VERSION": constants.CEREBELLUM_DAG_SCHEMA_VERSION,
            "DEFAULT_CEREBELLUM_STORE_DIR": constants.DEFAULT_CEREBELLUM_STORE_DIR,
            "EXECUTION_KIND_LOCAL": constants.EXECUTION_KIND_LOCAL,
            "TIER_LOCAL_CODE": constants.TIER_LOCAL_CODE,
            "TIER_SYSTEM1_JEV": constants.TIER_SYSTEM1_JEV,
            "TIER_SYSTEM2_ESCALATE": constants.TIER_SYSTEM2_ESCALATE,
        },
        "dag_runner": {
            "CerebellumDagRunner": dag_runner.CerebellumDagRunner,
        },
        "demotion_compiler": {
            "ActionSpaceDemotionCompiler": demotion_compiler.ActionSpaceDemotionCompiler,
            "demote_gui_trajectory": demotion_compiler.demote_gui_trajectory,
        },
        "demotion_rules": {
            "DEFAULT_DEMOTION_RULES": demotion_rules.DEFAULT_DEMOTION_RULES,
            "DemotionMatch": demotion_rules.DemotionMatch,
            "DemotionReport": demotion_rules.DemotionReport,
            "DemotionRule": demotion_rules.DemotionRule,
        },
        "demotion_verifier": {
            "DemotionEquivalenceReceipt": demotion_verifier.DemotionEquivalenceReceipt,
            "DemotionEquivalenceVerifier": demotion_verifier.DemotionEquivalenceVerifier,
            "verify_demotion_equivalence": demotion_verifier.verify_demotion_equivalence,
        },
        "ingest": {
            "ingest_cognitive_traces": ingest.ingest_cognitive_traces,
            "ingest_ghost_trace_v2": ingest.ingest_ghost_trace_v2,
            "ingest_multi_source_traces": ingest.ingest_multi_source_traces,
            "load_outcome_labels": ingest.load_outcome_labels,
        },
        "io_templates": {
            "_atomic_write_json": io_templates._atomic_write_json,
            "_read_json_or_jsonl": io_templates._read_json_or_jsonl,
        },
        "models": {
            "CerebellumCompileReport": models.CerebellumCompileReport,
            "CerebellumReplayReceipt": models.CerebellumReplayReceipt,
            "CompiledCerebellumDag": models.CompiledCerebellumDag,
            "FactoredSubPlaybook": models.FactoredSubPlaybook,
            "OutcomeLabel": models.OutcomeLabel,
        },
        "replay": {
            "replay_compiled_cerebellum": replay.replay_compiled_cerebellum,
        },
        "safety_motifs": {
            "assert_trajectory_compilation_safe": safety_motifs.assert_trajectory_compilation_safe,
            "check_tier_b_compilation_safety": safety_motifs.check_tier_b_compilation_safety,
            "factor_repeated_motifs": safety_motifs.factor_repeated_motifs,
        },
    }


__all__ = [
    *_EXPORTS,
    "distill_and_verify_trajectories",
    "get_compiler_cell_surface",
]
