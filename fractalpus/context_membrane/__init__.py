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
from fractalpus.context_membrane.sleep_briefing_fademem import (
    DEFAULT_BRIEFING_MAX_BYTES,
    DEFAULT_RETENTION_THRESHOLD,
    DEFAULT_STABILITY_SECONDS,
    MAX_BRIEFING_MAX_BYTES,
    REINFORCEMENT_FACTOR,
    AdaptiveScar,
    DomainBriefingPack,
    FadeMemScarManager,
    FadeMemSelection,
    JevProvenanceReceipt,
    SleepBriefingStore,
)

__all__ = [
    "CANONICAL_COUPLING_PAIRS",
    "CONSUMER_ROLES",
    "DEFAULT_BRIEFING_MAX_BYTES",
    "DEFAULT_RETENTION_THRESHOLD",
    "DEFAULT_STABILITY_SECONDS",
    "MAX_BRIEFING_MAX_BYTES",
    "REINFORCEMENT_FACTOR",
    "AdaptiveScar",
    "DomainBriefingPack",
    "EvidenceShard",
    "FadeMemScarManager",
    "FadeMemSelection",
    "JevProvenanceReceipt",
    "MembraneProjection",
    "SleepBriefingStore",
    "evaluate_joint_sufficiency",
    "extract_shards_from_raw_output",
    "project_for_consumer",
]
