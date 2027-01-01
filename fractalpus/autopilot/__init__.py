"""Fractalpus Autopilot: deterministic merge-train daemon and never-freeze branch-cut releases."""

from __future__ import annotations

from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    DaemonTickResult,
    PIDLockInfo,
    SubsystemReceipt,
)
from fractalpus.autopilot.merge_train_v2 import (
    BranchCutReleaseResult,
    MergeCycleResult,
    MergeTrainDaemonV2,
    MergeVerifyPipeline,
    MergeVerifyResult,
    MergeVerifyStageResult,
    NeverFreezeBranchCutRelease,
    PREligibilityResult,
    check_immutable_safety_rails,
    evaluate_pr_eligibility,
    extract_linked_issues,
    match_worktree_for_branch,
    normalize_release_version,
    order_disjoint_prs,
)
from fractalpus.autopilot.zero_intervention_certifier import (
    STAGE3_DAU_TARGET,
    AutonomyCheckDiagnostic,
    AutonomyEvidenceBundle,
    ZeroInterventionCertificationReceipt,
    certify_zero_intervention,
)

__all__ = [
    "STAGE3_DAU_TARGET",
    "AutonomyCheckDiagnostic",
    "AutonomyEvidenceBundle",
    "AutopilotDaemonSupervisor",
    "BranchCutReleaseResult",
    "DaemonTickResult",
    "MergeCycleResult",
    "MergeTrainDaemonV2",
    "MergeVerifyPipeline",
    "MergeVerifyResult",
    "MergeVerifyStageResult",
    "NeverFreezeBranchCutRelease",
    "PIDLockInfo",
    "PREligibilityResult",
    "SubsystemReceipt",
    "ZeroInterventionCertificationReceipt",
    "certify_zero_intervention",
    "check_immutable_safety_rails",
    "evaluate_pr_eligibility",
    "extract_linked_issues",
    "match_worktree_for_branch",
    "normalize_release_version",
    "order_disjoint_prs",
]


def evaluate_stage3_zero_intervention(
    evidence: AutonomyEvidenceBundle | dict[str, object] | None,
) -> ZeroInterventionCertificationReceipt:
    """Evaluate Stage-3 1M-DAU zero-intervention autonomy evidence and return its receipt."""
    return certify_zero_intervention(evidence)
