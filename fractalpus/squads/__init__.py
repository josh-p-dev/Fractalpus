"""Autonomous horizontal + vertical squad speciation package."""

from __future__ import annotations

from fractalpus.squads.catalog import (
    SPECIATED_SQUAD_CATALOG,
    list_speciated_squads,
    match_lane_to_speciated_squad,
)
from fractalpus.squads.speciation_engine import (
    JevClusteringReceipt,
    SpeciationAction,
    SpeciationEngine,
    SpeciationReport,
    SquadFitnessMetrics,
    StackTelemetry,
    cluster_domains_with_jev,
    load_repo_outcomes,
    resolve_squad_for_task,
    run_speciation_cycle,
    scan_repo_stack_telemetry,
)

__all__ = [
    "JevClusteringReceipt",
    "SPECIATED_SQUAD_CATALOG",
    "SpeciationAction",
    "SpeciationEngine",
    "SpeciationReport",
    "SquadFitnessMetrics",
    "StackTelemetry",
    "cluster_domains_with_jev",
    "list_speciated_squads",
    "load_repo_outcomes",
    "match_lane_to_speciated_squad",
    "resolve_squad_for_task",
    "run_speciation_cycle",
    "scan_repo_stack_telemetry",
]
