"""Fractalpus SmartScript Depot: registry, verifier, pinned store, and pipeline resolver."""

from .depot_registry import (
    DepotManifest,
    DepotPackEntry,
    DepotRegistry,
    DepotRegistryError,
    PackNotFoundError,
    PackRef,
)
from .depot_store import (
    DepotStore,
    InstalledPackRecord,
)
from .depot_verifier import (
    DepotVerificationError,
    VerificationResult,
    compute_sha256,
    verify_pack,
    verify_pack_or_raise,
)
from .pipeline_uses import (
    PipelineValidationError,
    ProvenanceReceipt,
    ResolvedPipeline,
    ResolvedStep,
    resolve_pipeline,
    validate_playbook_spec,
)

__all__ = [
    "DepotManifest",
    "DepotPackEntry",
    "DepotRegistry",
    "DepotRegistryError",
    "DepotStore",
    "DepotVerificationError",
    "InstalledPackRecord",
    "PackNotFoundError",
    "PackRef",
    "PipelineValidationError",
    "ProvenanceReceipt",
    "ResolvedPipeline",
    "ResolvedStep",
    "VerificationResult",
    "compute_sha256",
    "resolve_pipeline",
    "validate_playbook_spec",
    "verify_pack",
    "verify_pack_or_raise",
]
