"""Horizontal + Vertical Autonomous Squad Speciation Engine (strangler facade).

Cohesive implementation lives under ``fractalpus.squads.speciation_cells``:
- ``models_cell`` — dataclasses and stack-signal constants
- ``fitness_scoring_cell`` — outcome fitness metrics and niche divergence scoring
- ``lineage_store_cell`` — atomic lineage persistence, promotion gating, and retirement state
- ``speciation_planner_cell`` — telemetry scanning, Jev clustering, birth/split planning, and cycle orchestration
- ``roster_routing_cell`` — task-to-squad routing and complementary roster chemistry selection

All public exports, helper aliases, signatures, and monkeypatch targets remain
available on this facade module.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.specialization import (
    SpecializationStore,
    SquadBlueprintV1,
    SquadMemberV1,  # noqa: F401 — backward-compatible re-export
)
from fractalpus.specialization._helpers import (
    _normalize_owned_glob,
    normalize_task_family,
    partition_files_into_disjoint_globs,
)
from fractalpus.specialization.firewall import _check_overlay_boundary_firewall
from fractalpus.squads.catalog import (
    SPECIATED_SQUAD_CATALOG,
    _invoke_squad_spec_s0,
    list_speciated_squads,
    match_lane_to_speciated_squad,
    resolve_squad_spec_s0_binary,
)
from fractalpus.squads.speciation_cells import GENERIC_DIRS as _GENERIC_DIRS
from fractalpus.squads.speciation_cells import (
    JevClusteringReceipt,
    SpeciationAction,
    SpeciationReport,
    SquadFitnessMetrics,
    StackTelemetry,
    birth_squad_impl,
    cluster_domains_with_jev_impl,
    evaluate_and_promote_squad_candidate_impl,
    evaluate_squad_fitness_impl,
    load_repo_outcomes_impl,
    prune_underperformers_impl,
    resolve_squad_for_task_impl,
    run_speciation_cycle_impl,
    scan_repo_stack_telemetry_impl,
    select_complementary_roster_impl,
    specialize_and_split_impl,
)
from fractalpus.squads.speciation_cells import (
    read_jsonl_rows_safe as _read_jsonl_rows_safe_impl,
)
from fractalpus.squads.speciation_cells import (
    verify_receipt_chain_safe as _verify_receipt_chain_safe,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    as_float as _as_float,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    as_str_tuple as _as_str_tuple,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    canon_token as _canon_token,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    canonicalize_disjoint_globs as _canonicalize_disjoint_globs_impl,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    derive_disjoint_builder_globs as _derive_disjoint_builder_globs_impl,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    directory_glob_for_files as _directory_glob_for_files,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    file_has_signal_token as _file_has_signal_token,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    is_glob_broader as _is_glob_broader,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    normalize_outcome_row as _normalize_outcome_row_impl,
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    normalize_rel_path as _normalize_rel_path,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    slugify as _slugify,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    squad_id_for_domain as _squad_id_for_domain,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    tokenize as _tokenize,  # noqa: F401
)
from fractalpus.strangler_cells.smartscript_cli_and_speciation_helpers import (
    utc_now_iso as _utc_now_iso,  # noqa: F401
)

__all__ = [
    "SPECIATED_SQUAD_CATALOG",
    "JevClusteringReceipt",
    "SpeciationAction",
    "SpeciationEngine",
    "SpeciationReport",
    "SquadFitnessMetrics",
    "StackTelemetry",
    "cluster_domains_with_jev",
    "evaluate_and_promote_squad_candidate",
    "list_speciated_squads",
    "load_repo_outcomes",
    "match_lane_to_speciated_squad",
    "resolve_squad_for_task",
    "resolve_squad_spec_s0_binary",
    "run_speciation_cycle",
    "scan_repo_stack_telemetry",
    "select_complementary_roster",
]


def _normalize_outcome_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize either a RoleOutcomeEventV1 dict or a lightweight outcome dict."""
    return _normalize_outcome_row_impl(row, normalize_family=normalize_task_family)


def _emit_squad_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except ImportError:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"squads:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001 — optional telemetry emission must not break speciation
        return None


def _emit_speciation_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    return _emit_squad_decision_effect(
        organ_id="fractalpus.squads.speciation_engine",
        action=action,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        crashed=crashed,
        ops_dir=ops_dir,
        detail=detail,
    )


def _read_jsonl_rows_safe(path: Path) -> list[dict[str, Any]]:
    return _read_jsonl_rows_safe_impl(path, normalize_row=_normalize_outcome_row)


def _canonicalize_disjoint_globs(globs: Sequence[str]) -> tuple[str, ...]:
    """Remove proven redundancies and leave all other conflicts for the verifier."""
    return _canonicalize_disjoint_globs_impl(globs, normalize_glob=_normalize_owned_glob)


def _derive_disjoint_builder_globs(
    squad_id: str,
    domain_files: Sequence[str],
    explicit_globs: Sequence[str] = (),
) -> list[tuple[str, tuple[str, ...]]]:
    """Partition domain files into strictly disjoint horizontal builder slices."""
    return _derive_disjoint_builder_globs_impl(
        squad_id,
        domain_files,
        explicit_globs,
        normalize_glob=_normalize_owned_glob,
        partition_fn=partition_files_into_disjoint_globs,
        generic_dirs=_GENERIC_DIRS,
    )


def scan_repo_stack_telemetry(repo_root: str | Path) -> StackTelemetry:
    """Walk ``repo_root`` and collect stack, manifest, language, and domain signals."""
    return scan_repo_stack_telemetry_impl(repo_root)


def load_repo_outcomes(
    repo_root: str | Path,
    *,
    outcomes_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Load and deduplicate outcome events from repo JSONL stores."""
    return load_repo_outcomes_impl(
        repo_root,
        outcomes_path=outcomes_path,
        normalize_row=_normalize_outcome_row,
    )


def cluster_domains_with_jev(
    telemetry: StackTelemetry,
    outcomes: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    model: str | None = None,
    use_jev: bool | str = "auto",
    receipts_path: str | Path | None = None,
) -> JevClusteringReceipt:
    """Optionally score/cluster discovered domains via hosted Jev with receipt verification."""
    return cluster_domains_with_jev_impl(
        telemetry,
        outcomes,
        repo_root=repo_root,
        model=model,
        use_jev=use_jev,
        receipts_path=receipts_path,
        verify_receipt_fn=_verify_receipt_chain_safe,
    )


class SpeciationEngine:
    """Autonomous horizontal + vertical squad speciation lifecycle engine."""

    def birth_squad(
        self,
        squad_id: str,
        *,
        domain_signature: str,
        task_families: Sequence[str] = (),
        domain_files: Sequence[str] = (),
        builder_globs: Sequence[str] = (),
        parent_squad_sha256: str = "",
        reason: str = "speciated_from_telemetry",
        state: str = "ACTIVE",
        version: str = "1.0",
        config: Mapping[str, Any] | None = None,
    ) -> SquadBlueprintV1:
        """Construct a firewall-verified horizontal + vertical ``SquadBlueprintV1``."""
        return birth_squad_impl(
            squad_id,
            domain_signature=domain_signature,
            task_families=task_families,
            domain_files=domain_files,
            builder_globs=builder_globs,
            parent_squad_sha256=parent_squad_sha256,
            reason=reason,
            state=state,
            version=version,
            config=config,
            emit_effect=_emit_speciation_decision_effect,
            derive_globs_fn=_derive_disjoint_builder_globs,
        )

    def evaluate_squad_fitness(
        self,
        squad: SquadBlueprintV1,
        outcomes: Sequence[Mapping[str, Any]],
        *,
        solo_baseline_pass_rate: float = 0.5,
        min_evidence: int = 3,
        min_wilson_promote: float = 0.55,
    ) -> SquadFitnessMetrics:
        """Evaluate squad pass rate, Wilson CI, synergy lift, and promotion/prune eligibility."""
        return evaluate_squad_fitness_impl(
            squad,
            outcomes,
            solo_baseline_pass_rate=solo_baseline_pass_rate,
            min_evidence=min_evidence,
            min_wilson_promote=min_wilson_promote,
            emit_effect=_emit_speciation_decision_effect,
        )

    def specialize_and_split(
        self,
        squad: SquadBlueprintV1,
        outcomes: Sequence[Mapping[str, Any]],
        *,
        min_branch_evidence: int = 2,
        divergence_threshold: float = 0.25,
        config: Mapping[str, Any] | None = None,
    ) -> list[SquadBlueprintV1]:
        """Split a multi-domain squad into specialized sub-teams when outcomes diverge."""
        return specialize_and_split_impl(
            squad,
            outcomes,
            birth_fn=self.birth_squad,
            min_branch_evidence=min_branch_evidence,
            divergence_threshold=divergence_threshold,
            config=config,
            emit_effect=_emit_speciation_decision_effect,
        )

    def prune_underperformers(
        self,
        squads: Sequence[SquadBlueprintV1],
        fitness_by_id: Mapping[str, SquadFitnessMetrics],
        *,
        store: SpecializationStore | None = None,
        min_evidence: int = 3,
    ) -> tuple[list[SquadBlueprintV1], list[str], list[SpeciationAction]]:
        """Retire squads performing below solo baseline with sufficient evidence."""
        return prune_underperformers_impl(
            squads,
            fitness_by_id,
            store=store,
            min_evidence=min_evidence,
            emit_effect=_emit_speciation_decision_effect,
        )

    def run_speciation_cycle(
        self,
        repo_root: str | Path,
        *,
        use_jev: bool | str = "auto",
        persist: bool = True,
        min_evidence: int = 3,
        min_wilson_promote: float = 0.55,
        outcomes_path: str | Path | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> SpeciationReport:
        """Run the full horizontal + vertical speciation lifecycle for ``repo_root``."""
        return run_speciation_cycle_impl(
            self,
            repo_root,
            scan_fn=scan_repo_stack_telemetry,
            load_outcomes_fn=load_repo_outcomes,
            cluster_fn=cluster_domains_with_jev,
            emit_effect=_emit_speciation_decision_effect,
            use_jev=use_jev,
            persist=persist,
            min_evidence=min_evidence,
            min_wilson_promote=min_wilson_promote,
            outcomes_path=outcomes_path,
            config=config,
            store_cls=SpecializationStore,
        )


def run_speciation_cycle(
    repo_root: str | Path,
    *,
    use_jev: bool | str = "auto",
    persist: bool = True,
    min_evidence: int = 3,
    min_wilson_promote: float = 0.55,
    outcomes_path: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> SpeciationReport:
    """Convenience wrapper for ``SpeciationEngine().run_speciation_cycle(...)``."""
    return SpeciationEngine().run_speciation_cycle(
        repo_root,
        use_jev=use_jev,
        persist=persist,
        min_evidence=min_evidence,
        min_wilson_promote=min_wilson_promote,
        outcomes_path=outcomes_path,
        config=config,
    )


def resolve_squad_for_task(
    repo_root: str | Path,
    task_title: str,
    *,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    include_shadow: bool = True,
) -> SquadBlueprintV1 | None:
    """Select the highest-scoring non-retired squad matching a task."""
    return resolve_squad_for_task_impl(
        repo_root,
        task_title,
        owned_globs=owned_globs,
        repo_stack=repo_stack,
        include_shadow=include_shadow,
        invoke_s0=_invoke_squad_spec_s0,
        emit_effect=_emit_speciation_decision_effect,
        store_cls=SpecializationStore,
    )


def select_complementary_roster(
    candidates: Sequence[Mapping[str, Any]],
    *,
    required_skills: Sequence[str] = (),
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Select a complementary, disjoint-glob squad roster with zero hardcoded size caps."""
    return select_complementary_roster_impl(
        candidates,
        required_skills=required_skills,
        repo_root=repo_root,
        invoke_s0=_invoke_squad_spec_s0,
    )


def evaluate_and_promote_squad_candidate(
    squad_id: str,
    instructions: str,
    replay_tasks: Sequence[Any] = (),
    *,
    evaluator: Any = None,
    baseline_scores: Sequence[float] | None = None,
    min_lift: float = 0.0,
    current_state: str = "DRAFT",
    metadata: Mapping[str, Any] | None = None,
    self_reported_confidence: float | None = None,
    expired: bool = False,
    expiry_reason: str = "",
) -> dict[str, Any]:
    """Gate squad promotion through ``DRAFT -> SHADOW -> ACTIVE -> RETIRED``."""
    return evaluate_and_promote_squad_candidate_impl(
        squad_id,
        instructions,
        replay_tasks,
        evaluator=evaluator,
        baseline_scores=baseline_scores,
        min_lift=min_lift,
        current_state=current_state,
        metadata=metadata,
        self_reported_confidence=self_reported_confidence,
        expired=expired,
        expiry_reason=expiry_reason,
        firewall_check=_check_overlay_boundary_firewall,
    )
