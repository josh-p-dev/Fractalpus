"""Auto-compiler and ghost-trace compilation entrypoints for Procedural Cerebellum."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _slugify
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    CerebellumError,
    GroundingCascadeDriftResolver,
    TierBCompilationBlockedError,
    _analyze_cluster_parametrization,
    cluster_trajectories,
    normalize_trajectory,
)

from .constants import (
    CEREBELLUM_BUNDLE_FORMAT,
    CEREBELLUM_DAG_SCHEMA_VERSION,
    DEFAULT_CEREBELLUM_STORE_DIR,
)
from .demotion_compiler import ActionSpaceDemotionCompiler
from .demotion_rules import DemotionReport
from .ingest import ingest_ghost_trace_v2, ingest_multi_source_traces
from .io_templates import _auto_populate_step_anchor_ring
from .models import (
    CerebellumCompileReport,
    CompiledCerebellumDag,
    FactoredSubPlaybook,
    OutcomeLabel,
)
from .safety_motifs import (
    assert_trajectory_compilation_safe,
    factor_repeated_motifs,
)


class CerebellumAutoCompiler:
    """Compiles multi-source verified traces into sealed ``smartscript.v2`` Hybrid DAGs."""

    def __init__(
        self,
        *,
        min_support: int = 2,
        require_verified: bool = True,
        require_live_provenance: bool = True,
        factor_motifs: bool = True,
        min_motif_len: int = 2,
        min_motif_occurrences: int = 2,
        enable_action_demotion: bool = True,
        demotion_compiler: ActionSpaceDemotionCompiler | None = None,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> None:
        if min_support < 1:
            raise CerebellumError(f"min_support must be >= 1, got {min_support!r}")
        self.min_support = int(min_support)
        self.require_verified = bool(require_verified)
        self.require_live_provenance = bool(require_live_provenance)
        self.factor_motifs = bool(factor_motifs)
        self.min_motif_len = int(min_motif_len)
        self.min_motif_occurrences = int(min_motif_occurrences)
        self.enable_action_demotion = bool(enable_action_demotion)
        self.demotion_compiler = demotion_compiler or ActionSpaceDemotionCompiler()
        self.store_dir = Path(store_dir)

    def compile(
        self,
        *,
        ghost_traces: Sequence[Any] | Any = (),
        cognitive_traces: Sequence[Any] | Path | str = (),
        trajectories: Sequence[ActionTrajectory] = (),
        outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
        persist: bool = False,
        raise_on_tier_b: bool = False,
    ) -> CerebellumCompileReport:
        report = CerebellumCompileReport()

        # Ingest without filtering first so we can report rejected_unverified explicitly.
        all_ingested = ingest_multi_source_traces(
            ghost_traces=ghost_traces,
            cognitive_traces=cognitive_traces,
            trajectories=trajectories,
            outcome_labels=outcome_labels,
            require_verified=False,
        )
        report.total_ingested = len(all_ingested)

        safe_trajectories: list[ActionTrajectory] = []
        demotion_by_traj: dict[str, DemotionReport] = {}
        for traj in all_ingested:
            if self.require_verified and not traj.is_verified_deterministic():
                report.rejected_unverified.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "reason": "unverified_or_failed_steps",
                    }
                )
                continue

            # Fail-closed Tier-B safety check BEFORE redaction/normalization/compilation!
            try:
                assert_trajectory_compilation_safe(traj)
            except TierBCompilationBlockedError as exc:
                if raise_on_tier_b:
                    raise
                report.blocked_tier_b.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "reason": str(exc),
                    }
                )
                continue

            for traj_step in traj.steps:
                _auto_populate_step_anchor_ring(traj_step)

            norm_traj = normalize_trajectory(traj)
            if self.enable_action_demotion:
                dem_traj, dem_rep = self.demotion_compiler.demote_trajectory(norm_traj)
                demotion_by_traj[dem_traj.trajectory_id] = dem_rep
                safe_trajectories.append(dem_traj)
            else:
                safe_trajectories.append(norm_traj)

        clusters = cluster_trajectories(
            safe_trajectories,
            min_support=self.min_support,
            require_verified=self.require_verified,
            require_live_provenance=self.require_live_provenance,
        )
        report.total_clusters = len(clusters)

        if self.factor_motifs and clusters:
            subplaybooks, factored_lists = factor_repeated_motifs(
                clusters,
                min_motif_len=self.min_motif_len,
                min_motif_occurrences=self.min_motif_occurrences,
            )
            report.subplaybooks = subplaybooks
        else:
            subplaybooks = {}
            factored_lists = []
            for c in clusters:
                if c.trajectories:
                    _inferred_params, _var_fields, template_steps, _invariant_count = (
                        _analyze_cluster_parametrization(c.trajectories)
                    )
                    factored_lists.append([copy.deepcopy(s) for s in template_steps])
                else:
                    factored_lists.append([])

        agg_rules: list[str] = []
        for cluster, steps in zip(clusters, factored_lists):
            dag_id = f"cb-{_slugify(cluster.workflow_name)}-{cluster.fingerprint[:12]}"
            referenced_subs: dict[str, FactoredSubPlaybook] = {}
            stack = [
                s.sub_playbook_anchor.target_playbook_id
                for s in steps
                if s.sub_playbook_anchor is not None
            ]
            while stack:
                sp_id = stack.pop()
                if sp_id in referenced_subs or sp_id not in subplaybooks:
                    continue
                sp = subplaybooks[sp_id]
                referenced_subs[sp_id] = sp
                for child_step in sp.steps:
                    if child_step.sub_playbook_anchor is not None:
                        stack.append(child_step.sub_playbook_anchor.target_playbook_id)

            rep_dem: DemotionReport | None = None
            if cluster.trajectory_ids:
                rep_dem = demotion_by_traj.get(cluster.trajectory_ids[0])

            dag = CompiledCerebellumDag(
                dag_id=dag_id,
                workflow_name=cluster.workflow_name,
                version=1,
                schema_version=CEREBELLUM_DAG_SCHEMA_VERSION,
                bundle_format=CEREBELLUM_BUNDLE_FORMAT,
                fingerprint=cluster.fingerprint,
                provenance=cluster.trajectories[0].provenance if cluster.trajectories else "live_execution",
                support_count=cluster.support_count,
                source_trajectory_ids=list(cluster.trajectory_ids),
                input_schema=list(cluster.inferred_params),
                steps=steps,
                subplaybooks=referenced_subs,
                demoted_sequences_count=rep_dem.demoted_sequences_count if rep_dem else 0,
                demoted_steps_count=rep_dem.demoted_steps_count if rep_dem else 0,
                original_gui_steps_count=rep_dem.original_gui_steps_count if rep_dem else 0,
                demotion_ratio=rep_dem.demotion_ratio if rep_dem else 0.0,
                demotion_rules_applied=list(rep_dem.demotion_rules_applied) if rep_dem else [],
                demotion_receipts=copy.deepcopy(rep_dem.demotion_receipts) if rep_dem else [],
                blocked_unsafe_demotions=copy.deepcopy(rep_dem.blocked_unsafe_demotions) if rep_dem else [],
            ).seal()
            report.compiled_dags.append(dag)

            if rep_dem is not None:
                report.demoted_sequences_count += rep_dem.demoted_sequences_count
                report.demoted_steps_count += rep_dem.demoted_steps_count
                report.original_gui_steps_count += rep_dem.original_gui_steps_count
                for rname in rep_dem.demotion_rules_applied:
                    if rname not in agg_rules:
                        agg_rules.append(rname)
                report.demotion_receipts.extend(copy.deepcopy(rep_dem.demotion_receipts))
                report.blocked_unsafe_demotions.extend(copy.deepcopy(rep_dem.blocked_unsafe_demotions))

            if persist:
                target_path = self.store_dir / f"{dag.dag_id}.json"
                dag.save(target_path)
                report.persisted_paths.append(str(target_path))

        report.demotion_rules_applied = agg_rules
        report.demotion_ratio = (
            round(report.demoted_steps_count / report.original_gui_steps_count, 6)
            if report.original_gui_steps_count > 0
            else 0.0
        )

        return report

    @staticmethod
    def load_from_store(
        target: str | Path,
        *,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> CompiledCerebellumDag:
        candidate = Path(target)
        if candidate.is_file():
            return CompiledCerebellumDag.load(candidate)
        sdir = Path(store_dir)
        by_id = sdir / f"{target}.json"
        if by_id.is_file():
            return CompiledCerebellumDag.load(by_id)
        raise CerebellumError(f"Compiled cerebellum DAG not found: {target}")

    @staticmethod
    def list_store(
        *,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> list[dict[str, Any]]:
        sdir = Path(store_dir)
        if not sdir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(sdir.glob("*.json")):
            try:
                dag = CompiledCerebellumDag.load(path)
                seal_ok, seal_reason = dag.verify_seal()
                entries.append(
                    {
                        "dag_id": dag.dag_id,
                        "workflow_name": dag.workflow_name,
                        "path": str(path),
                        "dag_sha256": dag.dag_sha256,
                        "support_count": dag.support_count,
                        "subplaybook_count": len(dag.subplaybooks),
                        "seal_ok": seal_ok,
                        "seal_reason": seal_reason,
                    }
                )
            except Exception as exc:
                entries.append(
                    {
                        "dag_id": path.stem,
                        "path": str(path),
                        "seal_ok": False,
                        "seal_reason": f"load_error: {exc}",
                    }
                )
        return entries


def compile_from_ghost_traces(
    traces: Sequence[Any],
    *,
    require_live_provenance: bool = True,
    min_repetitions: int = 2,
    enable_action_demotion: bool = True,
    grounding_cascade: Any | None = None,
    store_dir: Path | str | None = None,
) -> CerebellumCompileReport:
    """Compile GhostTraceV2 objects, dicts, or JSON/JSONL paths into sealed DAGs."""
    ingested = ingest_ghost_trace_v2(traces, require_verified=False)
    rejected_non_live: list[dict[str, Any]] = []
    live_traces: list[ActionTrajectory] = []
    for traj in ingested:
        if require_live_provenance and traj.provenance != "live_execution":
            rejected_non_live.append(
                {
                    "trajectory_id": traj.trajectory_id,
                    "workflow_name": traj.workflow_name,
                    "provenance": traj.provenance,
                    "reason": "non_live_provenance",
                }
            )
            continue
        live_traces.append(traj)

    compiler = CerebellumAutoCompiler(
        min_support=min_repetitions,
        require_verified=True,
        require_live_provenance=require_live_provenance,
        enable_action_demotion=enable_action_demotion,
        store_dir=Path(store_dir) if store_dir is not None else DEFAULT_CEREBELLUM_STORE_DIR,
    )
    report = compiler.compile(
        ghost_traces=live_traces,
        persist=(store_dir is not None),
    )
    if rejected_non_live:
        report.rejected_unverified = rejected_non_live + report.rejected_unverified
        report.total_ingested = len(ingested)

    resolver = GroundingCascadeDriftResolver(cascade=grounding_cascade)
    report.drift_resolver = resolver
    for dag in report.compiled_dags:
        dag.drift_resolver = resolver
    return report
