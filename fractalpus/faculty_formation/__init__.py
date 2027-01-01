"""Autonomous faculty formation package for recurring verified friction.

Pure Python 3.10+ standard library implementation.
"""

from __future__ import annotations

from fractalpus.faculty_formation.clusterer import (
    DEFAULT_MIN_CLUSTER_EPISODES,
    FrictionCluster,
    FrictionEpisode,
    cluster_friction_episodes,
    normalize_signature,
)
from fractalpus.faculty_formation.proposer import (
    DEFAULT_FORBIDDEN_PATTERNS,
    FacultySpec,
    FacultyStatus,
    ProposalResult,
    ProposalStatus,
    load_faculty_registry,
    propose_faculty,
    save_faculty_registry,
    validate_faculty_firewall,
)
from fractalpus.faculty_formation.uplift_gate import (
    GateDecision,
    GateStatus,
    UpliftReceipt,
    evaluate_and_persist_faculty,
    verify_independent_uplift,
)

__all__ = [
    "DEFAULT_FORBIDDEN_PATTERNS",
    "DEFAULT_MIN_CLUSTER_EPISODES",
    "FacultySpec",
    "FacultyStatus",
    "FrictionCluster",
    "FrictionEpisode",
    "GateDecision",
    "GateStatus",
    "ProposalResult",
    "ProposalStatus",
    "UpliftReceipt",
    "cluster_friction_episodes",
    "evaluate_and_persist_faculty",
    "load_faculty_registry",
    "normalize_signature",
    "propose_faculty",
    "save_faculty_registry",
    "validate_faculty_firewall",
    "verify_independent_uplift",
]
