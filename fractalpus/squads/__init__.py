"""Autonomous horizontal + vertical squad speciation package."""

from __future__ import annotations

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
    "SpeciationAction",
    "SpeciationEngine",
    "SpeciationReport",
    "SquadFitnessMetrics",
    "StackTelemetry",
    "cluster_domains_with_jev",
    "load_repo_outcomes",
    "resolve_squad_for_task",
    "run_speciation_cycle",
    "scan_repo_stack_telemetry",
]
