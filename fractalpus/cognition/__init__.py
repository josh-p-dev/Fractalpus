"""Rev66 Frontier Cognition Mesh package (SS-01, SS-02, SS-08).

Exports:
- SS-01 (``authority_ladder``): Tier-1..5 standing-orders precedence physics
  and obligation-coverage verification.
- SS-02 (``owner_cognition_mesh``): Heterogeneous parallel owner cognition mesh
  with explicit ``partial_policy`` modes, disagreement preservation, and
  ``citation_check`` provenance verification.
- SS-08 (``sde_cascade_router``): Size-first SDE cascade router scoring
  ``(irreversibility, checkability, reasoning_depth)`` before billing/tier
  filtering.
"""

from __future__ import annotations

from fractalpus.cognition.authority_ladder import (
    AuthorityLadder,
    AuthorityTier,
    ConflictRecord,
    Directive,
    ObligationCoverageReport,
    PrecedenceResolution,
    resolve_precedence,
    verify_obligation_coverage,
    verify_ss01_invariants,
)
from fractalpus.cognition.owner_cognition_mesh import (
    CitationCheckReport,
    OwnerCognitionMesh,
    PartialPolicy,
    RealmArtifact,
    RealmDisagreement,
    SituationClaim,
    SituationModel,
    citation_check,
    verify_ss02_invariants,
)
from fractalpus.cognition.sde_cascade_router import (
    CascadeDecision,
    CascadeSimulationReceipt,
    SDECascadeRouter,
    SeatDescriptor,
    SeatRole,
    TaskProfile,
    score_task_profile,
    simulate_cascade,
    verify_ss08_invariants,
)

__all__ = [
    "AuthorityLadder",
    "AuthorityTier",
    "CascadeDecision",
    "CascadeSimulationReceipt",
    "CitationCheckReport",
    "ConflictRecord",
    "Directive",
    "ObligationCoverageReport",
    "OwnerCognitionMesh",
    "PartialPolicy",
    "PrecedenceResolution",
    "RealmArtifact",
    "RealmDisagreement",
    "SDECascadeRouter",
    "SeatDescriptor",
    "SeatRole",
    "SituationClaim",
    "SituationModel",
    "TaskProfile",
    "citation_check",
    "resolve_precedence",
    "score_task_profile",
    "simulate_cascade",
    "verify_obligation_coverage",
    "verify_ss01_invariants",
    "verify_ss02_invariants",
    "verify_ss08_invariants",
]
