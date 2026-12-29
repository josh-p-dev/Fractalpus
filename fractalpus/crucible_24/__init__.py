"""Honest 24-Cluster FOOM Crucible Harness package."""

from fractalpus.crucible_24.benchmark_runner import (
    CRUCIBLE_24_SCHEMA_VERSION,
    DEFAULT_24_CLUSTERS,
    ArmExecutionOutcome,
    ClusterEvaluationReceipt,
    Crucible24Report,
    Crucible24Runner,
    HoldoutCluster,
)
from fractalpus.crucible_24.wilson_stats import (
    DEFAULT_ALPHA,
    DEFAULT_Z_95,
    VERDICT_FALSIFIED_PRUNE_OVERHEAD,
    VERDICT_INSUFFICIENT_EVIDENCE,
    VERDICT_VERIFIED_WIN,
    CrucibleVerdict,
    SequentialEValueResult,
    WilsonInterval,
    compute_sequential_e_values,
    evaluate_crucible_verdict,
    wilson_interval,
)

__all__ = [
    "CRUCIBLE_24_SCHEMA_VERSION",
    "DEFAULT_24_CLUSTERS",
    "DEFAULT_ALPHA",
    "DEFAULT_Z_95",
    "VERDICT_FALSIFIED_PRUNE_OVERHEAD",
    "VERDICT_INSUFFICIENT_EVIDENCE",
    "VERDICT_VERIFIED_WIN",
    "ArmExecutionOutcome",
    "ClusterEvaluationReceipt",
    "Crucible24Report",
    "Crucible24Runner",
    "CrucibleVerdict",
    "HoldoutCluster",
    "SequentialEValueResult",
    "WilsonInterval",
    "compute_sequential_e_values",
    "evaluate_crucible_verdict",
    "wilson_interval",
]
