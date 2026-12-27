"""Consumer-specific Context Membrane and Joint-Sufficiency Projection."""

from __future__ import annotations

from fractalpus.context_membrane.joint_sufficiency import (
    CANONICAL_COUPLING_PAIRS,
    CONSUMER_ROLES,
    EvidenceShard,
    MembraneProjection,
    evaluate_joint_sufficiency,
    extract_shards_from_raw_output,
    project_for_consumer,
)

__all__ = [
    "CANONICAL_COUPLING_PAIRS",
    "CONSUMER_ROLES",
    "EvidenceShard",
    "MembraneProjection",
    "evaluate_joint_sufficiency",
    "extract_shards_from_raw_output",
    "project_for_consumer",
]
